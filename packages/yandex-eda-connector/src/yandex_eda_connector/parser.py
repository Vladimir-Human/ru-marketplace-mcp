"""Pure validation, JS card fetcher builder, price-truth normalization and JSON parsing for Yandex Eda Retail.

Zero network, filesystem, clock, or browser I/O lives in this module. All prices
flow through ``mcp_core.resilience.coerce_price`` so missing/zero/OOS values
always normalize to ``None`` (never ``0``).

Live-verified semantics (2026-12-04, eda.yandex.ru):
  * Multi-store search (``POST /eats/v1/full-text-search/v1/search``,
    ``selector="shop"``) returns only retail grocery stores (``business="shop"``)
    such as Перекрёсток, Пятёрочка, Дикси, Лента, ВкусВилл, Магнит, Азбука вкуса.
  * Empty search returns ``header.text == "Ничего не нашли, но есть:"`` alongside
    unrelated fallback places — detected explicitly and dropped so zero-match
    queries return honest ``count=0`` + ``info:no_results``.
  * Weighted produce carries ``weight_data`` (``price_per_kg``,
    ``promo_price_per_kg``, ``quantim_value_g``) alongside pack ``decimal_price``.
  * Product cards (``POST /api/v2/menu/product``) return ``price`` as the base
    price and ``promoPrice`` as the discounted buyer-payable price when an
    unconditional ``price_discount`` applies.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/host/port validation, SmartCaptcha detection, CDP JS fetch script generation and retail JSON parsing for Yandex Eda.
# SCOPE: Offline parsing, normalization and extractor source generation only; zero network, async, env, clock or filesystem I/O.
# KEYWORDS: routing fallback, unconfirmed storefront, menu identity, malformed place, false empty result, selling quantum, cashback
# DEPENDS: mcp_core.challenge, mcp_core.resilience; models_output; stdlib json,math,re,typing,urllib.parse.
# LINKS: M-YANDEX-EDA; M-YANDEX-EDA-PARSER; M-CHALLENGE; M-RESILIENCE; R-YANDEX-EDA-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant; R-GROCERY-LOCATION.evidence; R-OFFER-FRESHNESS.verification.
#        R-YANDEX-EDA-CONNECTOR.prices; R-COMPARE-BASKET.lines.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ALLOWED_HOSTS: Strict storefront hosts accepted by yandex_eda_card URL inputs.
# IMAGE_HOSTS: Strict image hosts allowed on returned thumbnail URLs.
# validate_eda_url: Strictly check scheme, host, dots, userinfo, control chars and standard port.
# validate_place_slug: Validate a Yandex Eda retail store slug.
# parse_card_reference: Parse URL, '<place_slug>/<public_id>' handle, or (public_id, place_slug) pair.
# build_card_fetch_js: Build an async JS in-page fetch extractor returning JSON.stringify with UTF-8 byte cap.
# detect_smartcaptcha: Detect positive Yandex SmartCaptcha signals via header, URL, payload or HTML body.
# parse_approval_rating: Parse Yandex Eda approval string ('92% (1785)') into (approval_percent, review_count).
# _selling_quantum_g: Require exact whole grams, never digits joined across an expression.
# parse_pack_weight: Keep display text, but require a native selling quantum to size a weighed item.
# parse_fts_search_response: Flag unreadable places and shop slugs, but skip restaurants and no-results suggestions.
# _fts_item_to_out: A closed shop rules out a sale; an open shop alone cannot confirm item stock.
# _has_conditional_markers: Honor explicit price conditions even when a badge also describes rewards.
# _reported_place: Match an independent place.slug; a routing argument alone never establishes the quoted store.
# parse_place_search_response / parse_card_response: Keep handles usable, mark absent evidence and reject mismatches.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.challenge import detect_challenge_html, detect_challenge_url

from yandex_eda_connector.models_output import YandexEdaCardResponse, YandexEdaSearchItemOut

# START_BLOCK_HOSTS_AND_IDS
ALLOWED_HOSTS: tuple[str, ...] = ("eda.yandex.ru",)
IMAGE_HOSTS: tuple[str, ...] = ("avatars.mds.yandex.net", "eda.yandex", "yastatic.net", "eda.yandex.ru")
SITE_BASE = "https://eda.yandex.ru"
API_HOST = "eda.yandex.ru"
RETAIL_NAV_URL = f"{SITE_BASE}/moscow/retail"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]")
_PLACE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,120}$", re.IGNORECASE)
_PUBLIC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{4,80}$", re.IGNORECASE)
_BRAND_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,80}$", re.IGNORECASE)
_RETAIL_PRODUCT_PATH_RE = re.compile(
    r"^/(?:[a-z0-9_-]+/)?retail/([a-z0-9_-]+)/product/([a-z0-9][a-z0-9_-]{4,80})/?$",
    re.IGNORECASE,
)

_EMPTY_HEADER_RE = re.compile(r"ничего\s+не\s+наш|не\s+найден|ничего\s+нет", re.IGNORECASE)
_APPROVAL_RE = re.compile(r"(\d{1,3})\s*%\s*(?:\(\s*([\d\s\u00a0\u2009\u202f]+)\s*\))?")
_PACK_RE = re.compile(r"(?P<num>\d+(?:[.,]\d+)?)\s*(?P<unit>кг|г|гр|л|мл|шт\.?|уп\.?)\b", re.IGNORECASE)
_GRAM_COUNT_RE = re.compile(r"[0-9]+|[0-9]{1,3}(?:[ \u00a0\u2009\u202f][0-9]{3})+")
_WEIGHTED_HINT_RE = re.compile(r"\b(?:вес|весов\w*|на\s+развес)\b", re.IGNORECASE)

_CONDITIONAL_PRICE_TYPES = frozenset({"yandex_plus", "ecombo", "ya_pay", "yapay", "yabank", "first_order"})
_CASHBACK_RE = re.compile(r"cashback|к[еэ]шб[еэ]к|балл")
_PROGRAM = r"(?:с плюсом|(?:с )?яндекс плюс|(?:с |при оплате )?яндекс пэй|с я\.пэй|по подписке|с подпиской)"
_PROGRAM_RE = re.compile(rf"\b{_PROGRAM}\b")
_ELIGIBILITY = rf"(?:только )?(?:{_PROGRAM}|на первый заказ)"
_RUB_LABEL = r"\d[\d .,]*₽"
_PRICE_CONDITION_RE = re.compile(rf"\b(?:цена|скидка)(?: {_RUB_LABEL}| \d+ ?%)? {_ELIGIBILITY}\b")
_QUALIFIED_AMOUNT_RE = re.compile(rf"{_RUB_LABEL} {_ELIGIBILITY}|{_PROGRAM} {_RUB_LABEL}")


def _scalar_str(value: Any) -> str:
    """Coerce scalar str/int IDs and slugs cleanly without leaking dict/list repr()."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _is_clean_host(raw_netloc: str, scheme: str, allowed: tuple[str, ...]) -> str | None:
    if not raw_netloc or "@" in raw_netloc or "\\" in raw_netloc or _CONTROL_CHAR_RE.search(raw_netloc):
        return None
    if "[" in raw_netloc or "]" in raw_netloc:
        return None
    host_part, sep, port_part = raw_netloc.partition(":")
    if sep:
        if not port_part.isdigit():
            return None
        port = int(port_part)
        if scheme == "https" and port != 443:
            return None
        if scheme == "http" and port != 80:
            return None
    host = host_part.lower()
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        return None
    if host not in allowed:
        return None
    return host


def validate_eda_url(url: str, *, allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS) -> urllib.parse.SplitResult | None:
    """Strictly validate a Yandex Eda URL for scheme, exact host, dots, userinfo and standard port."""
    if not isinstance(url, str) or _CONTROL_CHAR_RE.search(url):
        return None
    cleaned = url.strip()
    lowered = cleaned.lower()
    if not cleaned or "\\" in cleaned or ".." in cleaned or any(t in lowered for t in ("%2e", "%00", "%2f", "%5c")):
        return None
    try:
        parts = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if _is_clean_host(parts.netloc, parts.scheme, allowed_hosts) is None:
        return None
    return parts


def validate_place_slug(raw: str | None) -> str | None:
    """Validate a Yandex Eda retail store place_slug."""
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or not _PLACE_SLUG_RE.fullmatch(cleaned):
        return None
    return cleaned


def parse_card_reference(raw: str, *, place_slug: str | None = None) -> tuple[str, str] | None:
    """Resolve (place_slug, product_public_id) from URL, '<place>/<id>' handle, or (id, place_slug)."""
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw):
        return None
    cleaned = raw.strip()
    lowered = cleaned.lower()
    if not cleaned or "\\" in cleaned or ".." in cleaned or any(t in lowered for t in ("%2e", "%00", "%2f", "%5c")):
        return None

    explicit_place = validate_place_slug(place_slug) if place_slug is not None else None
    if place_slug is not None and explicit_place is None:
        return None

    if "://" in cleaned or cleaned.lower().startswith("eda.yandex.ru"):
        candidate = cleaned if "://" in cleaned else ""
        if not candidate:
            return None
        parts = validate_eda_url(candidate, allowed_hosts=ALLOWED_HOSTS)
        if parts is None:
            return None
        m = _RETAIL_PRODUCT_PATH_RE.fullmatch(parts.path)
        if not m:
            return None
        pub_id = m.group(2)
        qs = urllib.parse.parse_qs(parts.query)
        raw_place_vals = qs.get("placeSlug") or qs.get("place_slug")
        raw_url_place: str | None = raw_place_vals[0] if raw_place_vals else None
        if raw_url_place is not None:
            url_place = validate_place_slug(raw_url_place)
            if url_place is None:
                return None
        else:
            url_place = None
        resolved_place = url_place or explicit_place
        if not resolved_place:
            return None
        return resolved_place, pub_id

    # Composite '<place_slug>/<public_id>' or '<place_slug>:<public_id>'
    for sep in ("/", ":"):
        if sep in cleaned:
            left, _, right = cleaned.partition(sep)
            if sep in right:
                return None
            p_slug = validate_place_slug(left)
            if p_slug and _PUBLIC_ID_RE.fullmatch(right):
                return p_slug, right
            return None

    # Bare public_id + explicit place_slug
    if explicit_place and _PUBLIC_ID_RE.fullmatch(cleaned):
        return explicit_place, cleaned
    return None


def build_product_url(brand_slug: str | None, place_slug: str | None, public_id: str | None) -> str:
    """Build canonical eda.yandex.ru retail product URL from validated tokens."""
    if not (isinstance(public_id, str) and _PUBLIC_ID_RE.fullmatch(public_id.strip())):
        return ""
    p_slug = validate_place_slug(place_slug)
    b_slug = (brand_slug or "").strip()
    if not _BRAND_SLUG_RE.fullmatch(b_slug):
        b_slug = p_slug or "retail"
    base = f"{SITE_BASE}/retail/{b_slug}/product/{public_id.strip()}"
    return f"{base}?placeSlug={p_slug}" if p_slug else base


def sanitize_image_url(raw: Any) -> str | None:
    """Format template image URLs and enforce strict allowed image hosts/ports."""
    if isinstance(raw, dict):
        raw = raw.get("url")
    if not isinstance(raw, str) or _CONTROL_CHAR_RE.search(raw) or not raw.strip():
        return None
    url = raw.strip().replace("{w}x{h}", "500x500")
    parts = validate_eda_url(url, allowed_hosts=IMAGE_HOSTS)
    if parts is None or parts.scheme != "https":
        return None
    return url


# END_BLOCK_HOSTS_AND_IDS


# START_BLOCK_CDP_EXTRACTOR_AND_CAPTCHA
def build_card_fetch_js(
    place_slug: str,
    product_public_id: str,
    *,
    lat: float,
    lon: float,
    max_body_bytes: int,
    timeout_ms: int = 15000,
) -> str:
    """Build a self-contained async JS extractor for mcp_core.kit.render_json.

    Always returns JSON.stringify({...}) (never a raw JS object) and enforces
    UTF-8 response byte capping via ``new TextEncoder().encode(text).length``.
    """
    payload_json = json.dumps(
        {
            "place_slug": place_slug,
            "product_public_id": product_public_id,
            "with_categories": True,
            "location": {"latitude": lat, "longitude": lon},
        },
        ensure_ascii=False,
    )
    return f"""
async () => {{
    const pageUrl = (typeof location !== 'undefined' && location && location.href) ? String(location.href) : '';
    const pathname = (typeof location !== 'undefined' && location && location.pathname) ? String(location.pathname) : '';
    const title = (typeof document !== 'undefined' && document && document.title) ? String(document.title) : '';
    const pageCaptcha = pathname.toLowerCase().includes('/showcaptcha')
        || /smartcaptcha|вы\\s+не\\s+робот/i.test(title)
        || !!(typeof document !== 'undefined' && document && document.querySelector && document.querySelector(
            'form[action*="checkcaptcha"], [class*="SmartCaptcha"], script[src*="smartcaptcha"]'
        ));
    if (pageCaptcha) {{
        return JSON.stringify({{
            ok: false,
            status: 403,
            smartcaptcha: true,
            reason: 'SmartCaptcha rendered on eda.yandex.ru page',
            page_url: pageUrl,
            title: title,
        }});
    }}
    const maxBytes = {int(max_body_bytes)};
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), {int(timeout_ms)}) : null;
    try {{
        const resp = await fetch('/api/v2/menu/product?auto_translate=false', {{
            method: 'POST',
            credentials: 'same-origin',
            signal: ctrl ? ctrl.signal : undefined,
            headers: {{
                'Accept': 'application/json',
                'Content-Type': 'application/json',
                'X-Platform': 'eda_desktop_web',
                'X-App-Version': '17.0.0',
            }},
            body: {json.dumps(payload_json)},
        }});
        const text = await resp.text();
        const byteLen = new TextEncoder().encode(text).length;
        const captchaHdr = (resp.headers && resp.headers.get && resp.headers.get('x-yandex-captcha')) || '';
        const retryAfter = (resp.headers && resp.headers.get && resp.headers.get('retry-after')) || '';
        const ct = (resp.headers && resp.headers.get && resp.headers.get('content-type')) || '';
        if (byteLen > maxBytes) {{
            return JSON.stringify({{
                ok: false,
                status: resp.status,
                oversized: true,
                bytes: byteLen,
                page_url: pageUrl,
            }});
        }}
        return JSON.stringify({{
            ok: resp.ok,
            status: resp.status,
            content_type: ct,
            captcha_header: captchaHdr,
            retry_after: retryAfter,
            bytes: byteLen,
            text: text,
            page_url: pageUrl,
        }});
    }} catch (err) {{
        return JSON.stringify({{
            ok: false,
            status: 0,
            fetch_error: String(err),
            page_url: pageUrl,
        }});
    }} finally {{
        if (timer !== null) clearTimeout(timer);
    }}
}}
""".strip()


def detect_smartcaptcha(status: int, headers: Mapping[str, str] | None, body: str, url: str = "") -> str | None:
    """Return a positive diagnostic reason when Yandex SmartCaptcha is detected, else None."""
    if (url_match := detect_challenge_url(url)) and url_match.challenge_type == "smartcaptcha":
        return url_match.reason
    if headers:
        for key, value in headers.items():
            if key.lower() == "x-yandex-captcha" and str(value).strip():
                return f"x-yandex-captcha header ({str(value).strip()[:32]})"
    if "/showcaptcha" in (url or "").lower():
        return "SmartCaptcha redirect (/showcaptcha)"
    if isinstance(body, str) and body.strip():
        match = detect_challenge_html(body, url=url)
        if match is not None and (
            match.challenge_type == "smartcaptcha" or "вы не робот" in body.lower() or "smartcaptcha" in body.lower()
        ):
            return match.reason
        if status in (403, 200) and any(
            m in body.lower() for m in ("smartcaptcha", "/showcaptcha", "checkbox_captcha", "вы не робот")
        ):
            return "SmartCaptcha HTML wall"
    return None


# END_BLOCK_CDP_EXTRACTOR_AND_CAPTCHA


# START_BLOCK_NORMALIZATION
def clean_display_text(value: Any) -> str | None:
    """Strip soft hyphens and normalize whitespace."""
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\xad", "").replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned or None


def parse_approval_rating(rating_obj: Any) -> tuple[int | None, int | None]:
    """Parse Yandex Eda approval rating ('92% (1785)') into (approval_percent, review_count)."""
    text = rating_obj.get("text") if isinstance(rating_obj, Mapping) else rating_obj
    if not isinstance(text, str) or not text.strip():
        return None, None
    match = _APPROVAL_RE.search(text)
    if not match:
        return None, None
    pct = R.coerce_int(match.group(1))
    if pct is not None and not (0 <= pct <= 100):
        pct = None
    votes = R.coerce_int(match.group(2)) if match.group(2) else None
    if votes is not None and votes < 0:
        votes = None
    if votes == 0:
        pct = None
    return pct, votes


def _selling_quantum_g(weight_data: Mapping[str, Any]) -> int | None:
    """Only an unambiguous whole-gram count can corroborate the other alias."""
    grams = None
    for key in ("quantim_value_g", "quantum_value_g"):
        raw = weight_data.get(key)
        if raw is None:
            continue
        # The general display-count parser can strip punctuation and concatenate unrelated numbers.
        if isinstance(raw, str) and not _GRAM_COUNT_RE.fullmatch(raw.strip()):
            return None
        if isinstance(raw, float) and not raw.is_integer():
            return None
        value = R.coerce_int(raw)
        if value is None or value <= 0 or (grams is not None and grams != value):
            return None
        grams = value
    return grams


def parse_pack_weight(
    weight_raw: Any,
    weight_data: Mapping[str, Any] | None = None,
    *,
    title: str | None = None,
) -> tuple[str | None, float | None, str | None, bool]:
    """Parse pack/quantum weight text and weighted-produce metadata."""
    weight_text = clean_display_text(weight_raw)
    wd = weight_data if isinstance(weight_data, Mapping) else {}
    is_weighted = bool(wd) or bool(title and _WEIGHTED_HINT_RE.search(title))

    quantum_g = _selling_quantum_g(wd)
    if quantum_g is not None:
        if quantum_g >= 1000 and quantum_g % 100 == 0:
            return weight_text or f"{quantum_g / 1000:g} кг", quantum_g / 1000.0, "kg", True
        return weight_text or f"{quantum_g} г", float(quantum_g), "g", True

    # A label can size a fixed pack, but cannot establish a missing sale step for weighed produce.
    if is_weighted or not weight_text:
        return weight_text, None, None, is_weighted
    match = _PACK_RE.search(weight_text)
    if not match:
        return weight_text, None, None, is_weighted
    try:
        amount = float(match.group("num").replace(",", "."))
    except ValueError:
        return weight_text, None, None, is_weighted
    if not math.isfinite(amount) or amount <= 0:
        return weight_text, None, None, is_weighted
    unit_map = {"г": "g", "гр": "g", "кг": "kg", "мл": "ml", "л": "l", "шт": "pcs", "уп": "pcs"}
    return weight_text, amount, unit_map.get(match.group("unit").lower().rstrip(".")), is_weighted


def compute_unit_price(
    price_rub: float | None,
    pack_amount: float | None,
    pack_unit: str | None,
    *,
    weight_data: Mapping[str, Any] | None = None,
    conditional_promo: bool = False,
) -> tuple[float | None, str | None]:
    """Compute per-kg/l/piece unit price strictly from everyday price_rub (or weight_data)."""
    if price_rub is None or not (math.isfinite(price_rub) and price_rub > 0):
        return None, None
    if isinstance(weight_data, Mapping) and weight_data:
        promo_kg = None if conditional_promo else R.coerce_price(weight_data.get("promo_price_per_kg"))
        reg_kg = R.coerce_price(weight_data.get("price_per_kg"))
        per_kg = promo_kg if promo_kg is not None else reg_kg
        if per_kg is not None:
            return round(per_kg, 2), "₽/кг"
    if pack_amount is None or pack_unit is None or not (math.isfinite(pack_amount) and pack_amount > 0):
        return None, None
    if pack_unit == "g":
        return round(price_rub / (pack_amount / 1000.0), 2), "₽/кг"
    if pack_unit == "kg":
        return round(price_rub / pack_amount, 2), "₽/кг"
    if pack_unit == "ml":
        return round(price_rub / (pack_amount / 1000.0), 2), "₽/л"
    if pack_unit == "l":
        return round(price_rub / pack_amount, 2), "₽/л"
    if pack_unit == "pcs":
        return round(price_rub / pack_amount, 2), "₽/шт"
    return None, None


def _legacy_price_condition(fields: tuple[Any, ...], *, reward_type: bool) -> bool:
    """A badge type can describe points and its text can independently qualify the price."""
    labels = [text.lower() for value in fields if (text := clean_display_text(value))]
    if any(_PRICE_CONDITION_RE.search(label) for label in labels):
        return True
    if reward_type:
        return False  # A program or amount alone can refer to the reward.
    for label in labels:
        # A bare amount must stand on its own: “10 ₽ с Плюсом” can also be part of a cashback promise.
        if any(_QUALIFIED_AMOUNT_RE.fullmatch(part.strip()) for part in re.split(r"\+|\bи\b", label)):
            return True
    if any(_CASHBACK_RE.search(label) for label in labels):
        return False
    # Keep standalone legacy labels and bare promoTypes identifiers.
    return any(label in _CONDITIONAL_PRICE_TYPES or _PROGRAM_RE.search(label) for label in labels)


def _has_conditional_markers(item: Mapping[str, Any]) -> bool:
    """Check each badge independently: exact price roles survive a simultaneous reward."""
    for key in ("badges", "promoTypes", "promo_types"):
        entries = item.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            reward_type = False
            if isinstance(entry, str):
                fields: tuple[Any, ...] = (entry,)
            elif isinstance(entry, Mapping):
                meta = entry.get("meta")
                kinds = (entry.get("type"), meta.get("type") if isinstance(meta, Mapping) else None)
                roles = {kind.strip().lower() for kind in kinds if isinstance(kind, str)}
                # A reward type such as yandex_plus_cashback is not a Plus price type.
                if roles & _CONDITIONAL_PRICE_TYPES:
                    return True
                reward_type = any(_CASHBACK_RE.search(role) for role in roles)
                payload = entry.get("payload")
                text = payload.get("text") if isinstance(payload, Mapping) else None
                fields = (
                    entry.get("name"),
                    entry.get("text"),
                    text.get("value") if isinstance(text, Mapping) else None,
                )
            else:
                continue
            if _legacy_price_condition(fields, reward_type=reward_type):
                return True
    return False


def _extract_cashback(item: Mapping[str, Any]) -> float | None:
    for key in ("cashback", "plus_cashback", "plusCashback"):
        val = item.get(key)
        cb = R.coerce_price(val.get("amount") or val.get("value")) if isinstance(val, Mapping) else R.coerce_price(val)
        if cb is not None:
            return cb
    return None


def _parse_numeric_measure(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) and val >= 0 else None
    if isinstance(raw, str):
        m = re.search(r"(\d+(?:[.,]\d+)?)", raw.replace("\u00a0", " "))
        if m:
            try:
                val = float(m.group(1).replace(",", "."))
                return val if math.isfinite(val) and val >= 0 else None
            except ValueError:
                return None
    return None


# END_BLOCK_NORMALIZATION


# START_BLOCK_RESPONSE_PARSERS
def _fts_item_to_out(
    raw: Mapping[str, Any],
    *,
    place_slug: str,
    store_title: str | None,
    brand_slug: str | None,
    store_available: bool | None,
) -> tuple[YandexEdaSearchItemOut, bool]:
    pub_id = _scalar_str(raw.get("public_id")) or _scalar_str(raw.get("id")) or None
    slug = _scalar_str(raw.get("slug")) or None
    title = clean_display_text(raw.get("title") or raw.get("name"))
    in_stock = R.coerce_int(raw.get("in_stock"))
    if in_stock is not None and in_stock < 0:
        in_stock = None

    is_available: bool | None
    if store_available is False or in_stock == 0 or raw.get("available") is False:
        is_available = False
    elif (in_stock is not None and in_stock > 0) or raw.get("available") is True:
        is_available = True
    else:
        is_available = None

    conditional = _has_conditional_markers(raw)
    conditional_only = False
    price_rub: float | None = None
    old_price_rub: float | None = None
    discount_pct: int | None = None
    plus_price_rub: float | None = None
    cashback_pts: float | None = None

    if is_available is not False:
        cur = R.coerce_price(raw.get("decimal_price"))
        if cur is None:
            cur = R.coerce_price(raw.get("price"))
        old = R.coerce_price(raw.get("decimal_old_price"))
        if old is None:
            old = R.coerce_price(raw.get("old_price"))
        cashback_pts = _extract_cashback(raw)
        if conditional:
            plus_price_rub = cur
            price_rub = old if (old is not None and (cur is None or old > cur)) else None
            conditional_only = price_rub is None and plus_price_rub is not None
        else:
            price_rub = cur
            if price_rub is not None and old is not None and old > price_rub:
                old_price_rub = old
                discount_pct = round(((old - price_rub) / old) * 100)

    wd = raw.get("weight_data") if isinstance(raw.get("weight_data"), Mapping) else None
    w_text, p_amt, p_unit, is_w = parse_pack_weight(raw.get("weight"), wd, title=title)
    u_price, u_unit = compute_unit_price(price_rub, p_amt, p_unit, weight_data=wd, conditional_promo=conditional)
    approval_pct, review_cnt = parse_approval_rating(raw.get("rating"))

    gallery = raw.get("gallery")
    img_url = sanitize_image_url(gallery[0]) if isinstance(gallery, list) and gallery else None
    if img_url is None:
        img_url = sanitize_image_url(raw.get("picture"))

    item = YandexEdaSearchItemOut(
        product_id=pub_id,
        card_handle=f"{place_slug}/{pub_id}" if (place_slug and pub_id) else None,
        slug=slug,
        place_slug=place_slug,
        quoted_place_slug=place_slug,
        store_title=store_title,
        brand_slug=brand_slug,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_price_rub,
        discount_percent=discount_pct,
        plus_price_rub=plus_price_rub,
        plus_cashback_points=cashback_pts,
        weight_text=w_text,
        pack_amount=p_amt,
        pack_unit=p_unit,
        is_weighted=is_w,
        unit_price_rub=u_price,
        unit_price_unit=u_unit,
        is_available=is_available,
        in_stock=in_stock,
        approval_percent=approval_pct,
        review_count=review_cnt,
        is_adult=raw.get("adult") if isinstance(raw.get("adult"), bool) else None,
        url=build_product_url(brand_slug, place_slug, pub_id) or None,
        image_url=img_url,
    )
    return item, conditional_only


def _validate_search_items(parsed_rows: list[tuple[YandexEdaSearchItemOut, bool]], *, malformed: bool) -> list[str]:
    if not parsed_rows:
        if malformed:
            raise ValueError("Yandex Eda retail product records were unreadable")
        return []
    items = [it for it, _ in parsed_rows]
    conditional_only_count = sum(1 for _, cond_only in parsed_rows if cond_only)
    warnings: list[str] = []
    if malformed:
        warnings.append("shape_drift: some Yandex Eda retail product records were unreadable")
    all_oos = all(it.is_available is False for it in items)
    all_cond = conditional_only_count == len(items)
    if all_oos:
        warnings.append("info:all_out_of_stock: every returned Yandex Eda retail item is out of stock")
    elif all_cond:
        warnings.append("info:conditional_price_only: items carried only conditional prices")
    elif conditional_only_count > 0:
        warnings.append(
            f"info:conditional_price_only: {conditional_only_count}/{len(items)} items showed only conditional prices"
        )
    warnings.extend(R.validate_items([it.model_dump() for it in items], require_title=True, absent_price=None))
    everyday_candidates = [
        it.model_dump() for it, cond_only in parsed_rows if it.is_available is not False and not cond_only
    ]
    if everyday_candidates:
        for warn in R.validate_items(everyday_candidates, require_title=False, absent_price="no_prices_on_page"):
            if warn not in warnings:
                warnings.append(warn)
    return warnings


def parse_fts_search_response(
    payload: Any, *, limit: int = 20
) -> tuple[list[YandexEdaSearchItemOut], int, list[str], bool]:
    """Parse /eats/v1/full-text-search/v1/search JSON strictly for retail grocery stores (business='shop')."""
    if not isinstance(payload, Mapping):
        raise ValueError("Yandex Eda search response is not a JSON object")
    blocks = payload.get("blocks")
    if not isinstance(blocks, list):
        raise ValueError("Yandex Eda search response missing 'blocks' array")

    header = payload.get("header")
    header_text = clean_display_text(header.get("text")) if isinstance(header, Mapping) else None
    if header_text and _EMPTY_HEADER_RE.search(header_text):
        return [], 0, [], True

    parsed_rows: list[tuple[YandexEdaSearchItemOut, bool]] = []
    stores_seen: set[str] = set()
    malformed = False
    for block in blocks:
        if not isinstance(block, Mapping) or block.get("type") != "places":
            continue
        places = block.get("payload")
        if not isinstance(places, list):
            malformed = True
            continue
        for place in places:
            if not isinstance(place, Mapping):
                malformed = True
                continue
            if place.get("business") != "shop":
                continue
            p_slug = validate_place_slug(_scalar_str(place.get("slug")))
            if not p_slug:
                malformed = True
                continue
            store_title = clean_display_text(place.get("title") or place.get("name"))
            brand_obj = place.get("brand")
            b_slug = (_scalar_str(brand_obj.get("slug")) or None) if isinstance(brand_obj, Mapping) else None
            store_avail = place.get("available") if isinstance(place.get("available"), bool) else None
            raw_items = place.get("items")
            if not isinstance(raw_items, list):
                malformed = True
                continue
            for raw_it in raw_items:
                if not isinstance(raw_it, Mapping):
                    malformed = True
                    continue
                item, cond_only = _fts_item_to_out(
                    raw_it,
                    place_slug=p_slug,
                    store_title=store_title,
                    brand_slug=b_slug,
                    store_available=store_avail,
                )
                stores_seen.add(p_slug)
                parsed_rows.append((item, cond_only))
                if len(parsed_rows) >= limit:
                    break
            if len(parsed_rows) >= limit:
                break
        if len(parsed_rows) >= limit:
            break

    warnings = _validate_search_items(parsed_rows, malformed=malformed)
    return [it for it, _ in parsed_rows], len(stores_seen), warnings, not parsed_rows


_UNCONFIRMED_PLACE = "info:place_unconfirmed: place_slug is the requested route; the store was not reported"


def _reported_place(place: object, requested: str) -> str | None:
    raw = place.get("slug") if isinstance(place, Mapping) else None
    reported = _scalar_str(raw)
    if reported and reported.lower() != requested.strip().lower():
        raise ValueError(f"Yandex Eda place_slug mismatch: requested {requested!r}, got {reported!r}")
    return validate_place_slug(raw)


def parse_place_search_response(
    payload: Any,
    *,
    place_slug: str,
    limit: int = 20,
) -> tuple[list[YandexEdaSearchItemOut], list[str], bool]:
    """Parse /api/v1/menu/search JSON scoped to one retail grocery store."""
    if not isinstance(payload, Mapping):
        raise ValueError("Yandex Eda store search response is not a JSON object")
    blocks = payload.get("blocks")
    if not isinstance(blocks, list):
        raise ValueError("Yandex Eda store search response missing 'blocks' array")

    reported = _reported_place(payload.get("place"), place_slug)
    parsed_rows: list[tuple[YandexEdaSearchItemOut, bool]] = []
    malformed = False
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        pl = block.get("payload")
        if not isinstance(pl, Mapping):
            continue
        products = pl.get("products")
        if "products" not in pl:
            continue  # Other menu blocks carry no product collection.
        if not isinstance(products, list):
            malformed = True
            continue
        for raw in products:
            if not isinstance(raw, Mapping):
                malformed = True
                continue
            item, cond_only = _menu_item_to_search_out(raw, place_slug=place_slug)
            item.quoted_place_slug = reported
            parsed_rows.append((item, cond_only))
            if len(parsed_rows) >= limit:
                break
        if len(parsed_rows) >= limit:
            break

    warnings = _validate_search_items(parsed_rows, malformed=malformed)
    if not parsed_rows:
        return [], [], True
    if reported is None:
        warnings.insert(0, _UNCONFIRMED_PLACE)
    return [it for it, _ in parsed_rows], warnings, False


def _extract_menu_item_prices(
    raw: Mapping[str, Any],
) -> tuple[bool | None, float | None, float | None, int | None, float | None, float | None, bool, bool]:
    in_stock = R.coerce_int(raw.get("inStock") if "inStock" in raw else raw.get("in_stock"))
    if in_stock is not None and in_stock < 0:
        in_stock = None
    avail_raw = raw.get("available")
    is_available: bool | None
    if avail_raw is False or in_stock == 0:
        is_available = False
    elif avail_raw is True or (in_stock is not None and in_stock > 0):
        is_available = True
    else:
        is_available = None

    if is_available is False:
        return False, None, None, None, None, None, False, False

    base_price = R.coerce_price(raw.get("decimalPrice"))
    if base_price is None:
        base_price = R.coerce_price(raw.get("price"))
    promo_price = R.coerce_price(raw.get("decimalPromoPrice"))
    if promo_price is None:
        promo_price = R.coerce_price(raw.get("promoPrice"))
    cashback = _extract_cashback(raw)
    conditional = _has_conditional_markers(raw)

    if conditional:
        plus_p = promo_price if promo_price is not None else base_price
        everyday = (
            base_price if (promo_price is not None and base_price is not None and base_price > promo_price) else None
        )
        return is_available, everyday, None, None, plus_p, cashback, True, (everyday is None and plus_p is not None)

    if promo_price is not None and base_price is not None and promo_price < base_price:
        disc = round(((base_price - promo_price) / base_price) * 100)
        return is_available, promo_price, base_price, disc, None, cashback, False, False

    return (
        is_available,
        (base_price if base_price is not None else promo_price),
        None,
        None,
        None,
        cashback,
        False,
        False,
    )


def _menu_item_to_search_out(raw: Mapping[str, Any], *, place_slug: str) -> tuple[YandexEdaSearchItemOut, bool]:
    pub_id = _scalar_str(raw.get("public_id")) or _scalar_str(raw.get("uid")) or None
    slug = _scalar_str(raw.get("slug")) or None
    title = clean_display_text(raw.get("name") or raw.get("title"))
    in_stock = R.coerce_int(raw.get("inStock"))
    if in_stock is not None and in_stock < 0:
        in_stock = None
    is_avail, price_rub, old_rub, disc, plus_rub, cb, cond, cond_only = _extract_menu_item_prices(raw)
    wd = raw.get("weight_data") if isinstance(raw.get("weight_data"), Mapping) else None
    w_text, p_amt, p_unit, is_w = parse_pack_weight(raw.get("weight"), wd, title=title)
    u_price, u_unit = compute_unit_price(price_rub, p_amt, p_unit, weight_data=wd, conditional_promo=cond)
    approval_pct, review_cnt = parse_approval_rating(raw.get("rating"))

    item = YandexEdaSearchItemOut(
        product_id=pub_id,
        card_handle=f"{place_slug}/{pub_id}" if (place_slug and pub_id) else None,
        slug=slug,
        place_slug=place_slug,
        title=title,
        price_rub=price_rub,
        old_price_rub=old_rub,
        discount_percent=disc,
        plus_price_rub=plus_rub,
        plus_cashback_points=cb,
        weight_text=w_text,
        pack_amount=p_amt,
        pack_unit=p_unit,
        is_weighted=is_w,
        unit_price_rub=u_price,
        unit_price_unit=u_unit,
        is_available=is_avail,
        in_stock=in_stock,
        approval_percent=approval_pct,
        review_count=review_cnt,
        is_adult=raw.get("adult") if isinstance(raw.get("adult"), bool) else None,
        url=build_product_url(None, place_slug, pub_id) or None,
        image_url=sanitize_image_url(raw.get("picture")),
    )
    return item, cond_only


def _extract_detailed_data(
    detailed: Any,
) -> tuple[
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    list[str],
    float | None,
    float | None,
    float | None,
    float | None,
    str | None,
]:
    brand = ingredients = shelf_life = storage = manufacturer = img_url = None
    cal = prot = fat = carb = None
    cats: list[str] = []
    if not isinstance(detailed, list):
        return brand, ingredients, shelf_life, storage, manufacturer, cats, cal, prot, fat, carb, img_url
    for blk in detailed:
        pl = blk.get("payload") if isinstance(blk, Mapping) else None
        if not isinstance(pl, Mapping):
            continue
        if img_url is None and isinstance(pl.get("pictures"), list) and pl["pictures"]:
            img_url = sanitize_image_url(pl["pictures"][0])
        if isinstance(pl.get("categories"), list):
            for c in pl["categories"]:
                if isinstance(c, Mapping) and c.get("name"):
                    cname = clean_display_text(c["name"])
                    if cname and cname not in cats:
                        cats.append(cname)
        if isinstance(pl.get("energy_values"), list):
            for ev in pl["energy_values"]:
                if not isinstance(ev, Mapping):
                    continue
                ename = (clean_display_text(ev.get("name")) or "").lower()
                val = _parse_numeric_measure(ev.get("value"))
                if "ккал" in ename or "энерг" in ename:
                    cal = val
                elif "белк" in ename:
                    prot = val
                elif "жир" in ename:
                    fat = val
                elif "углев" in ename:
                    carb = val
        if isinstance(pl.get("product_descriptions"), list):
            for desc in pl["product_descriptions"]:
                if not isinstance(desc, Mapping):
                    continue
                dtitle = (clean_display_text(desc.get("title")) or "").lower()
                dtext = clean_display_text(desc.get("text"))
                if not dtext:
                    continue
                if "состав" in dtitle and not ingredients:
                    ingredients = dtext
                elif "срок годности" in dtitle and not shelf_life:
                    shelf_life = dtext
                elif "условия хранения" in dtitle and not storage:
                    storage = dtext
                elif "производитель" in dtitle and not manufacturer:
                    manufacturer = dtext
                elif dtitle == "бренд" and not brand:
                    brand = dtext
    return brand, ingredients, shelf_life, storage, manufacturer, cats, cal, prot, fat, carb, img_url


def parse_card_response(
    payload: Any,
    *,
    requested_place_slug: str,
    requested_public_id: str,
    tier: str,
) -> tuple[YandexEdaCardResponse, list[str]]:
    """Require the requested product and reject a contrary place; keep a missing place unconfirmed."""
    if not isinstance(payload, Mapping):
        raise ValueError("Yandex Eda card response is not a JSON object")
    raw = payload.get("menu_item")
    if not isinstance(raw, Mapping):
        raise ValueError("Yandex Eda card response missing 'menu_item' object")

    returned_id = _scalar_str(raw.get("public_id")) or _scalar_str(raw.get("uid"))
    if returned_id.lower() != requested_public_id.strip().lower():
        raise ValueError(f"Yandex Eda card ID mismatch: requested {requested_public_id!r}, got {returned_id!r}")

    raw_place = payload.get("place")
    place: Mapping[str, Any] = raw_place if isinstance(raw_place, Mapping) else {}
    returned_place = _reported_place(place, requested_place_slug)

    store_title = clean_display_text(place.get("name"))
    brand_obj = place.get("brand")
    brand_slug = (_scalar_str(brand_obj.get("slug")) or None) if isinstance(brand_obj, Mapping) else None
    title = clean_display_text(raw.get("name") or raw.get("title"))
    in_stock = R.coerce_int(raw.get("inStock"))
    if in_stock is not None and in_stock < 0:
        in_stock = None

    is_avail, price_rub, old_rub, disc, plus_rub, cb, cond, cond_only = _extract_menu_item_prices(raw)
    wd = raw.get("weight_data") if isinstance(raw.get("weight_data"), Mapping) else None
    w_text, p_amt, p_unit, is_w = parse_pack_weight(raw.get("weight"), wd, title=title)
    u_price, u_unit = compute_unit_price(price_rub, p_amt, p_unit, weight_data=wd, conditional_promo=cond)
    approval_pct, review_cnt = parse_approval_rating(raw.get("rating"))

    (
        brand,
        ingredients,
        shelf_life,
        storage,
        manufacturer,
        cats,
        cal,
        prot,
        fat,
        carb,
        detail_img,
    ) = _extract_detailed_data(payload.get("detailed_data"))

    img_url = detail_img or sanitize_image_url(raw.get("picture"))
    warnings: list[str] = []
    if returned_place is None:
        warnings.append(_UNCONFIRMED_PLACE)
    if is_avail is False:
        warnings.append("info:out_of_stock: product is currently out of stock in the selected store")
    elif cond_only:
        warnings.append("info:conditional_price_only: product showed only a conditional price")
    elif price_rub is None:
        warnings.append("price_missing: Yandex Eda card carried no readable everyday price")

    card = YandexEdaCardResponse(
        status="success",
        product_id=returned_id,
        sku_id=_scalar_str(raw.get("sku_id")) or None,
        slug=_scalar_str(raw.get("slug")) or None,
        place_slug=returned_place or requested_place_slug,
        quoted_place_slug=returned_place,
        store_title=store_title,
        brand_slug=brand_slug,
        title=title,
        brand=brand,
        description=clean_display_text(raw.get("description")),
        price_rub=price_rub,
        old_price_rub=old_rub,
        discount_percent=disc,
        plus_price_rub=plus_rub,
        plus_cashback_points=cb,
        weight_text=w_text,
        pack_amount=p_amt,
        pack_unit=p_unit,
        is_weighted=is_w,
        unit_price_rub=u_price,
        unit_price_unit=u_unit,
        is_available=is_avail,
        in_stock=in_stock,
        approval_percent=approval_pct,
        review_count=review_cnt,
        is_adult=raw.get("adult") if isinstance(raw.get("adult"), bool) else None,
        ingredients=ingredients,
        shelf_life=shelf_life,
        storage_conditions=storage,
        manufacturer=manufacturer,
        categories=cats,
        calories_per_100g=cal,
        protein_per_100g=prot,
        fat_per_100g=fat,
        carbs_per_100g=carb,
        url=build_product_url(brand_slug, returned_place or requested_place_slug, returned_id),
        image_url=img_url,
        tier_used=tier,
    )
    for warn in R.validate_offer(card.model_dump(exclude={"meta"}), require_title=True):
        if warn not in warnings:
            warnings.append(warn)
    return card, warnings


# END_BLOCK_RESPONSE_PARSERS
