"""Pure parsing and validation logic for GGSel (ggsel.net / api.ggsel.com) payloads.

Zero network calls, zero I/O, zero async code — every function takes raw strings
or decoded JSON structures and returns normalized dicts/primitives so offline
tests exercise the exact production parser against real live captures.

Key upstream truths verified live on api.ggsel.com / ggsel.net (2026-12-04):
- Card responses carry ``price: 0`` alongside ``price_wmr`` (RUB), ``price_wmz``
  (USD), ``price_wme`` (EUR), and ``prices.{RUB,USD,EUR}.basic_price``; bare
  ``price`` is NEVER treated as the product price.
- Non-RUB quotes (``USD``/``EUR``, or fallback when ``price_wmr`` is missing)
  stay in ``price_native`` + ``currency`` with ``price_rub=None``.
- ``is_active == False`` marks inactive/out-of-stock listings and clears all
  price and promo fields to ``None``.
- ``content_type_id`` maps cleanly to GGSel's delivery taxonomy (e.g. 2=key,
  48=gift, 31=offline_activation, 25=rental, 1=account), refined with explicit
  title cues (e.g. ``Общий Аккаунт`` -> ``shared_account``).
- Fetch-only ``api.ggsel.com`` is strictly rejected in ``extract_product_id``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate GGSel product IDs, URLs, currencies, delivery types, search and card payloads purely offline.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, json, re, urllib.parse, collections.abc, typing.
# LINKS: M-GGSEL; M-KIT; M-RESILIENCE; R-GGSEL-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/API_HOST/PAGE_HOSTS/FETCH_HOSTS: Strict host allowlist constants for ggsel.net and api.ggsel.com.
# CONTENT_TYPE_MAP: Upstream GGSel content_type_id -> normalized delivery_type mapping.
# extract_product_id: Strictly validate bare numeric IDs or ggsel.net product URLs (rejecting API hosts, bad dots, userinfo, control chars, non-standard ports).
# product_url/image_url: Build canonical ggsel.net product links and safe img.ggsel.net preview URLs.
# parse_cursor: Validate and decode an opaque search_after cursor JSON array.
# classify_delivery_type/extract_region: Detect digital traps and explicit regions honestly without fabricating.
# resolve_prices: Enforce RUB vs non-RUB currency discipline and OOS promo clearing.
# parse_search_payload: Parse POST /elastic/goods/query JSON envelope.
# parse_card_payload: Parse GET /goods/<id> JSON envelope with strict id_goods identity verification.
# looks_like_challenge: Detect anti-bot HTML walls in non-JSON bodies.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://ggsel.net"
API_HOST = "api.ggsel.com"
API_BASE = f"https://{API_HOST}"
PAGE_HOSTS: tuple[str, ...] = ("ggsel.net", "www.ggsel.net")
FETCH_HOSTS: tuple[str, ...] = (*PAGE_HOSTS, API_HOST)
_IMAGE_HOSTS: tuple[str, ...] = ("img.ggsel.net", "static.ggsel.com")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("data.items[].id_goods",),
    ("data.items[].name",),
    ("data.items[].price_wmr", "data.items[].price_wmz", "data.items[].price_wme"),
)

CONTENT_TYPE_MAP: dict[int, str] = {
    1: "account",
    2: "key",
    6: "topup",
    8: "topup",
    9: "topup",
    18: "subscription",
    19: "dlc",
    23: "software",
    25: "rental",
    26: "key",
    29: "account",
    30: "key",
    31: "offline_activation",
    33: "activation",
    47: "account",
    48: "gift",
    50: "topup",
    51: "topup",
    52: "topup",
    53: "gift",
    54: "activation",
    56: "gift",
    57: "subscription",
    58: "subscription",
}

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_PRODUCT_PATH_RE = re.compile(r"^(?:/(?:ru|en))?/catalog/product/(?:[a-zA-Z0-9._-]{1,220}-)?([1-9]\d{0,11})/?$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,220}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NBSP_RE = re.compile(r"&nbsp;?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "qrator",
    "ddos-guard",
    "checking your browser",
    "cf-browser-verification",
    "cf-challenge",
    "turnstile",
    "smartcaptcha",
    "servicepipe",
    "just a moment",
    "captcha-container",
    "enable javascript and cookies to continue",
)

_NEGATED_TRAP_RE = re.compile(
    r"(?i)\b(?:(?:не|not)\s+(?:это\s+|является\s+|a\s+|an\s+)?|(?:без|no)\s+)"
    r"(?:аренд\w*|прокат|rent(?:al)?|"
    r"офф?лайн(?:\s*[-–]?\s*(?:активац\w*|аккаунт\w*))?|offline(?:\s+(?:activation|account))?|"
    r"общ(?:ий|его|ая|ую|ие)\s+акк\w*|общ\.\s*акк\w*|shared\s+account|п[23]\b|p[23]\b)"
)

# High-risk trap cues in titles/descriptions override generic content_type_id values.
_TRAP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rental", re.compile(r"(?i)(?:аренд\w*|прокат|\brent(?:al)?\b)")),
    (
        "offline_activation",
        re.compile(
            r"(?i)(?:офф?лайн|offline|автономн\w*\s+режим|без\s+guard|no\s+guard|\bп[23]\b|\bp[23]\b(?:\s*[-–]\s*актив|\s+актив)?)"
        ),
    ),
    ("shared_account", re.compile(r"(?i)(?:общ(?:ий|его|ая|ую|ие)\s+акк\w*|общ\.\s*акк\w*|shared\s+account)")),
)

_GENERAL_DELIVERY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "subscription",
        re.compile(
            r"(?i)(?:подписк\w*|subscription|game\s*pass|discord\s*nitro|spotify\s*premium|chatgpt\s*(?:plus|pro|go)|claude\s*(?:pro|max))"
        ),
    ),
    (
        "topup",
        re.compile(
            r"(?i)(?:пополнен\w*|пополнить|top[- ]?up|баланс\w*\s+steam|robux|робукс|v-?bucks|в-?бакс|карт[аы]\s+оплат|gift\s*card)"
        ),
    ),
    ("gift", re.compile(r"(?i)(?:гифт\w*|\bgift\b|подарк\w*)")),
    ("key", re.compile(r"(?i)(?:ключ\w*|\bkey\b|cd[- ]?key|код\s+активац|лиценз\w*)")),
    (
        "activation",
        re.compile(r"(?i)(?:на\s+ваш\s+акк\w*|for\s+your\s+account|покупка\s+на\s+акк\w*|без\s+входа|активац\w*)"),
    ),
    ("account", re.compile(r"(?i)(?:аккаунт\w*|\baccount\b)")),
)

_EXCL_PREFIX = r"(?:кроме|без|не\s+для|except|excl\.?|not\s+for)"
_RU_TOKEN = r"(?:ру|рф|ru|росси\w*|russia)"
_REGION_EXCLUSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "GLOBAL (excl. RU/CIS)",
        re.compile(rf"(?i)\b{_EXCL_PREFIX}\s+{_RU_TOKEN}\b[^a-zа-яё0-9]{{0,5}}(?:(?:и|and)\s+)?(?:снг|cis)\b"),
    ),
    (
        "GLOBAL (excl. RU/BY)",
        re.compile(
            rf"(?i)\b{_EXCL_PREFIX}\s+{_RU_TOKEN}\b[^a-zа-яё0-9]{{0,5}}(?:(?:и|and)\s+)?(?:рб|rb|by|беларус\w*|belarus)\b"
        ),
    ),
    (
        "GLOBAL (excl. RU)",
        re.compile(rf"(?i)\b{_EXCL_PREFIX}\s+{_RU_TOKEN}\b"),
    ),
)

_EXCLUDED_CLAUSE_RE = re.compile(
    rf"(?i)\b{_EXCL_PREFIX}\s+(?:[a-zа-яё0-9]{{1,15}}(?:\s*(?:[/,&+]|и|and)\s*[a-zа-яё0-9]{{1,15}}){{0,3}})"
)

_REGION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("RU/CIS", re.compile(r"(?i)(?:\b(?:рф|ru)\s*[/+,-]\s*(?:снг|cis)\b|\b(?:снг|cis)\s*[/+,-]\s*(?:рф|ru)\b)")),
    ("GLOBAL", re.compile(r"(?i)(?:\bglobal\b|\bworld(?:wide)?\b|все\s+регион|любой\s+регион|\bмир\b)")),
    ("RU", re.compile(r"(?i)(?:\bрф\b|\bru\b|росси[яию]|работает\s+в\s+рф)")),
    ("CIS", re.compile(r"(?i)(?:\bснг\b|\bcis\b)")),
    ("TR", re.compile(r"(?i)(?:\btry\b|\btl\b|турци[яию]|\bturkey\b)")),
    ("KZ", re.compile(r"(?i)(?:\bkzt\b|\bkz\b|\bкз\b|казахстан)")),
    ("UA", re.compile(r"(?i)(?:\buah\b|\bua\b|украин)")),
    ("EU", re.compile(r"(?i)(?:\beu\b|европ)")),
    ("US", re.compile(r"(?i)(?:\busa?\b|\bсша\b)")),
)

_MAX_DESCRIPTION_CHARS = 2_000
_MAX_OPTIONS = 20
_MAX_VARIANTS = 40
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_LINKS
def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _strict_parse_url(raw: str, allowed_hosts: tuple[str, ...]) -> urllib.parse.SplitResult | None:
    """Strictly validate URL scheme, host, dots, userinfo, control chars, and standard ports."""
    if not raw or _has_control_chars(raw) or "\\" in raw:
        return None
    stripped = raw.strip()
    if not stripped or stripped.startswith("//"):
        return None

    candidate = stripped
    try:
        parts = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None

    if not parts.scheme:
        if "://" in candidate or candidate.startswith("/"):
            return None
        candidate = "https://" + candidate
        try:
            parts = urllib.parse.urlsplit(candidate)
        except ValueError:
            return None

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None

    netloc_host = parts.netloc.split(":", 1)[0]
    if not netloc_host or netloc_host.startswith(".") or netloc_host.endswith(".") or ".." in netloc_host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if scheme == "https" and port not in (None, 443):
        return None
    if scheme == "http" and port not in (None, 80):
        return None

    host = (parts.hostname or "").lower()
    if not host or host != netloc_host.lower():
        return None
    if host not in {h.lower() for h in allowed_hosts}:
        return None
    if ".." in parts.path.split("/"):
        return None
    return parts


def extract_product_id(product_id_or_url: str) -> str | None:
    """Extract a validated numeric GGSel product id from a bare id or ggsel.net product URL.

    Strictly rejects fetch-only ``api.ggsel.com``, foreign hosts, userinfo, control chars,
    trailing/leading/double host dots, non-standard ports, and traversal paths.
    """
    if not isinstance(product_id_or_url, str) or _has_control_chars(product_id_or_url):
        return None
    raw = product_id_or_url.strip()
    if not raw:
        return None
    if _BARE_ID_RE.fullmatch(raw):
        return raw

    parts = _strict_parse_url(raw, PAGE_HOSTS)
    if parts is None:
        return None

    match = _PRODUCT_PATH_RE.fullmatch(parts.path)
    return match.group(1) if match else None


def product_url(product_id: str, slug: object = None) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS`` (R-OUTPUT-PAGE-URLS)."""
    pid = (product_id or "").strip()
    if not _BARE_ID_RE.fullmatch(pid):
        return ""
    clean_slug = slug.strip().strip("/") if isinstance(slug, str) else ""
    rel = (
        f"/catalog/product/{clean_slug}" if clean_slug and _SLUG_RE.fullmatch(clean_slug) else f"/catalog/product/{pid}"
    )
    return page_link(rel, SITE_BASE, PAGE_HOSTS)


def image_url(raw_image: object) -> str:
    """Keep a validated HTTPS img.ggsel.net / static.ggsel.com image URL, else empty."""
    if not isinstance(raw_image, str) or not raw_image.strip():
        return ""
    candidate = raw_image.strip()
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    parsed = _strict_parse_url(candidate, _IMAGE_HOSTS)
    if parsed is None or parsed.scheme.lower() != "https":
        return ""
    return urllib.parse.urlunsplit(parsed)


def clean_markup(value: object, *, max_chars: int = _MAX_DESCRIPTION_CHARS) -> str:
    """Strip HTML tags and collapse whitespace into bounded plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _NBSP_RE.sub(" ", value)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        return text[: max_chars - 3].rstrip() + "..."
    return text


def parse_cursor(raw_cursor: str | None) -> list[Any] | None:
    """Validate and decode an opaque JSON-array ``search_after`` cursor token."""
    if raw_cursor is None:
        return None
    text = raw_cursor.strip()
    if not text or len(text) > 300:
        raise ValueError("cursor must be a non-empty JSON array of at most 300 characters")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"cursor is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list) or not (1 <= len(parsed) <= 8):
        raise ValueError("cursor must decode to a JSON array of 1..8 sort tokens")
    for tok in parsed:
        if isinstance(tok, bool) or not isinstance(tok, (int, float, str)):
            raise ValueError("cursor tokens must be scalar numbers or strings")
        if isinstance(tok, float) and not math.isfinite(tok):
            raise ValueError("cursor numeric tokens must be finite")
    return parsed


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_CURRENCY_DELIVERY_STOCK
def classify_delivery_type(title: str, *, content_type_id: int | None = None, description: str = "") -> str | None:
    """Detect delivery/access form: check non-negated traps in title, then description, before content_type_id/benign cues."""
    clean_title = _NEGATED_TRAP_RE.sub(" ", title)
    clean_desc = _NEGATED_TRAP_RE.sub(" ", description[:_MAX_DESCRIPTION_CHARS]) if description else ""

    for label, pattern in _TRAP_PATTERNS:
        if pattern.search(clean_title):
            return label
    if clean_desc:
        for label, pattern in _TRAP_PATTERNS:
            if pattern.search(clean_desc):
                return label
    if content_type_id is not None and content_type_id in CONTENT_TYPE_MAP:
        mapped = CONTENT_TYPE_MAP[content_type_id]
        # Avoid classifying explicit "покупка на ваш аккаунт" as a sold account even if content_type_id=1.
        if mapped == "account" and re.search(r"(?i)(?:на\s+ваш\s+акк|for\s+your\s+account)", clean_title):
            return "activation"
        return mapped
    for label, pattern in _GENERAL_DELIVERY_PATTERNS:
        if pattern.search(clean_title):
            return label
    return None


def extract_region(title: str) -> str | None:
    """Extract an explicit region qualifier from a listing title without inverting exclusions."""
    if not title:
        return None
    for label, pattern in _REGION_EXCLUSION_PATTERNS:
        if pattern.search(title):
            return label
    positive_text = _EXCLUDED_CLAUSE_RE.sub(" ", title)
    for label, pattern in _REGION_PATTERNS:
        if pattern.search(positive_text):
            return label
    return None


def parse_in_stock(raw_active: object) -> bool | None:
    """Map GGSel ``is_active`` boolean/int/string to availability."""
    if raw_active is None:
        return None
    if isinstance(raw_active, bool):
        return raw_active
    if isinstance(raw_active, int):
        if raw_active == 1:
            return True
        if raw_active == 0:
            return False
        return None
    if isinstance(raw_active, str):
        low = raw_active.strip().lower()
        if low in {"1", "true"}:
            return True
        if low in {"0", "false"}:
            return False
    return None


def _price_from_prices_map(raw: Mapping[str, Any], cur: str) -> tuple[float | None, float | None]:
    prices_map = raw.get("prices")
    if not isinstance(prices_map, Mapping):
        return None, None
    entry = prices_map.get(cur)
    if not isinstance(entry, Mapping):
        return None, None
    current = R.coerce_price(entry.get("price"))
    if current is None:
        current = R.coerce_price(entry.get("basic_price"))
    old = R.coerce_price(entry.get("old_price"))
    return current, old


# START_CONTRACT: resolve_prices
# PURPOSE: Extract RUB or non-RUB prices from GGSel fields without ever placing foreign amounts in price_rub.
# INPUTS: Raw item/card mapping, requested currency ('RUB'|'USD'|'EUR'), and parsed in_stock flag.
# OUTPUTS: (price_rub, price_native, currency, old_price_rub, discount_percent, warnings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: resolve_prices
def resolve_prices(
    raw: Mapping[str, Any],
    *,
    requested_currency: str = "RUB",
    in_stock: bool | None = None,
) -> tuple[float | None, float | None, str | None, float | None, int | None, list[str]]:
    """Resolve GGSel prices honoring currency separation and clearing stale prices when inactive."""
    req = requested_currency.strip().upper()
    if in_stock is False:
        return None, None, req, None, None, []

    warnings: list[str] = []
    rub_map_p, rub_map_old = _price_from_prices_map(raw, "RUB")
    usd_map_p, usd_map_old = _price_from_prices_map(raw, "USD")
    eur_map_p, eur_map_old = _price_from_prices_map(raw, "EUR")

    wmr = R.coerce_price(raw.get("price_wmr")) or rub_map_p
    wmz = R.coerce_price(raw.get("price_wmz")) or usd_map_p
    wme = R.coerce_price(raw.get("price_wme")) or eur_map_p

    if req == "USD":
        if wmz is None:
            return None, None, "USD", None, None, warnings
        disc: int | None = None
        if usd_map_old is not None and usd_map_old > wmz:
            pct = round((1.0 - wmz / usd_map_old) * 100)
            disc = pct if 0 < pct < 100 else None
        return None, round(wmz, 2), "USD", None, disc, warnings

    if req == "EUR":
        if wme is None:
            return None, None, "EUR", None, None, warnings
        disc_e: int | None = None
        if eur_map_old is not None and eur_map_old > wme:
            pct = round((1.0 - wme / eur_map_old) * 100)
            disc_e = pct if 0 < pct < 100 else None
        return None, round(wme, 2), "EUR", None, disc_e, warnings

    # Default RUB path: ONLY genuine RUB (price_wmr / prices.RUB) enters price_rub.
    if wmr is not None:
        price_rub = round(wmr, 2)
        ref_old = rub_map_old
        if ref_old is None:
            cat_disc = raw.get("category_discount")
            if cat_disc is None and isinstance(raw.get("category"), Mapping):
                cat_disc = raw["category"].get("discount")
            ref_old = R.coerce_price(cat_disc)
        old_price_rub: float | None = None
        discount_percent: int | None = None
        if ref_old is not None and ref_old > price_rub:
            old_price_rub = round(ref_old, 2)
            pct = round((1.0 - price_rub / old_price_rub) * 100)
            discount_percent = pct if 0 < pct < 100 else None
        return price_rub, None, "RUB", old_price_rub, discount_percent, warnings

    # If RUB quote is absent but USD/EUR exists, report honestly in price_native (NEVER price_rub!).
    if wmz is not None:
        return None, round(wmz, 2), "USD", None, None, warnings
    if wme is not None:
        return None, round(wme, 2), "EUR", None, None, warnings

    return None, None, "RUB", None, None, warnings


# END_BLOCK_CURRENCY_DELIVERY_STOCK


# START_BLOCK_PAYLOAD_PARSERS
def _parse_search_item(raw: Mapping[str, Any], *, requested_currency: str) -> tuple[dict[str, Any], list[str]]:
    raw_id = R.coerce_int(raw.get("id_goods"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""
    title = clean_markup(raw.get("name"), max_chars=400)
    in_stock = parse_in_stock(raw.get("is_active"))
    content_type_id = R.coerce_int(raw.get("content_type_id"))

    price_rub, price_native, currency, old_price_rub, discount_percent, price_warnings = resolve_prices(
        raw,
        requested_currency=requested_currency,
        in_stock=in_stock,
    )

    sales_count = R.coerce_int(raw.get("cnt_sell"))
    if sales_count is not None and sales_count < 0:
        sales_count = None

    row = {
        "product_id": product_id,
        "title": title,
        "price_rub": price_rub,
        "price_native": price_native,
        "currency": currency,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "delivery_type": classify_delivery_type(title, content_type_id=content_type_id),
        "content_type_id": content_type_id,
        "region": extract_region(title),
        "in_stock": in_stock,
        "is_preorder": bool(raw.get("is_preorder")),
        "instant_delivery": bool(raw.get("autoselling")),
        "sales_count": sales_count,
        "unit_desc": clean_markup(raw.get("unit_name"), max_chars=80),
        "url": product_url(product_id, raw.get("url")),
        "image": image_url(raw.get("image")),
    }
    return row, price_warnings


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse POST /elastic/goods/query JSON into normalized items, total count, and next_cursor.
# INPUTS: Decoded JSON object and requested currency.
# OUTPUTS: Dict with items, total_available, next_cursor, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift.
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any, *, requested_currency: str = "RUB") -> dict[str, Any]:
    """Parse ``POST /elastic/goods/query`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("search payload is missing required 'data' object")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("search payload is missing required 'data.items' list")

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    skipped = 0
    last_sort: list[Any] | None = None
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        row, row_warnings = _parse_search_item(entry, requested_currency=requested_currency)
        items.append(row)
        parser_warnings.extend(row_warnings)
        sort_tokens = entry.get("sort")
        if isinstance(sort_tokens, list) and sort_tokens:
            last_sort = sort_tokens

    if skipped:
        parser_warnings.append(f"malformed_rows: skipped {skipped} non-object item(s) in data.items[]")
    if raw_items and not items:
        raise ValueError("every entry in search data.items[] was a non-object")
    if items and all(not (it["product_id"] or it["title"] or it["price_rub"] or it["price_native"]) for it in items):
        raise ValueError("search data.items[] carry no product_id, title, or price")

    total_available = R.coerce_int(data.get("total"))
    if total_available is not None and total_available < 0:
        total_available = None
    next_cursor = json.dumps(last_sort, separators=(",", ":")) if (items and last_sort) else None

    return {
        "items": items,
        "total_available": total_available,
        "next_cursor": next_cursor,
        "parser_warnings": parser_warnings,
    }


def _extract_category_path(raw_cat: object) -> list[str]:
    crumbs: list[str] = []
    cur = raw_cat
    for _ in range(10):
        if not isinstance(cur, Mapping):
            break
        label = clean_markup(cur.get("breadcrumbs_title"), max_chars=100)
        if label:
            crumbs.append(label)
        cur = cur.get("parent")
    crumbs.reverse()
    return crumbs


def _extract_options(raw_options: object) -> list[dict[str, Any]]:
    if not isinstance(raw_options, list):
        return []
    groups: list[dict[str, Any]] = []
    for opt in raw_options:
        if len(groups) >= _MAX_OPTIONS:
            break
        if not isinstance(opt, Mapping):
            continue
        label = clean_markup(opt.get("label"), max_chars=200)
        if not label:
            continue
        opt_type = clean_markup(opt.get("type"), max_chars=40)
        req_raw = opt.get("required")
        required = bool(req_raw) if isinstance(req_raw, bool) else str(req_raw).strip() == "1"
        variants: list[dict[str, Any]] = []
        raw_variants = opt.get("variants")
        if isinstance(raw_variants, list):
            for var in raw_variants:
                if len(variants) >= _MAX_VARIANTS:
                    break
                if not isinstance(var, Mapping):
                    continue
                vlabel = clean_markup(var.get("text"), max_chars=200)
                if not vlabel:
                    continue
                mod = clean_markup(var.get("modify"), max_chars=60)
                is_default = bool(var.get("default"))
                variants.append({"label": vlabel, "price_modifier": mod, "is_default": is_default})
        groups.append({"label": label, "option_type": opt_type, "required": required, "variants": variants})
    return groups


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse GET /goods/<id> JSON and strictly verify requested product identity.
# INPUTS: Decoded JSON object, validated numeric requested_id, and requested currency.
# OUTPUTS: Dict with status ('ok' or 'not_found'), normalized card fields, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on missing required fields or id_goods mismatch.
# END_CONTRACT: parse_card_payload
def parse_card_payload(
    payload: Any,
    *,
    requested_id: str,
    requested_currency: str = "RUB",
) -> dict[str, Any]:
    """Parse ``GET /goods/<id>`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")
    if payload.get("success") is False and not isinstance(payload.get("data"), Mapping):
        msg = clean_markup(payload.get("message"), max_chars=200) or f"product {requested_id} not found"
        return {"status": "not_found", "message": msg}

    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("card payload is missing required 'data' object")

    raw_id = R.coerce_int(data.get("id_goods"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""
    if not product_id:
        raise ValueError("card payload carries no valid numeric id_goods")
    if product_id != requested_id:
        raise ValueError(f"card id mismatch: requested {requested_id}, got {product_id}")

    title = clean_markup(data.get("name"), max_chars=400)
    if not title:
        raise ValueError(f"card payload for id={requested_id} carries no product title")

    in_stock = parse_in_stock(data.get("is_active"))
    price_rub, price_native, currency, old_price_rub, discount_percent, price_warnings = resolve_prices(
        data,
        requested_currency=requested_currency,
        in_stock=in_stock,
    )

    raw_category = data.get("category")
    category: Mapping[str, Any] = raw_category if isinstance(raw_category, Mapping) else {}
    content_type_id = R.coerce_int(category.get("content_type_id"))

    rating = R.coerce_rating(data.get("rating"))
    if rating is not None and rating <= 0:
        rating = None

    sales_count = R.coerce_int(data.get("cnt_sell"))
    if sales_count is not None and sales_count < 0:
        sales_count = None
    good_feedback = R.coerce_int(data.get("cnt_goodresponses"))
    if good_feedback is not None and good_feedback < 0:
        good_feedback = None
    bad_feedback = R.coerce_int(data.get("cnt_badresponses"))
    if bad_feedback is not None and bad_feedback < 0:
        bad_feedback = None

    raw_seller = data.get("seller")
    seller: Mapping[str, Any] = raw_seller if isinstance(raw_seller, Mapping) else {}
    seller_id_int = R.coerce_int(seller.get("id_seller"))
    seller_id = str(seller_id_int) if seller_id_int is not None and seller_id_int > 0 else ""
    seller_name = clean_markup(seller.get("name_seller"), max_chars=120)
    seller_rating = R.coerce_rating(seller.get("rating"))
    if seller_rating is not None and seller_rating <= 0:
        seller_rating = None

    description = clean_markup(data.get("info"), max_chars=_MAX_DESCRIPTION_CHARS)
    additional_info = clean_markup(data.get("add_info"), max_chars=1_000)

    return {
        "status": "ok",
        "product_id": product_id,
        "title": title,
        "price_rub": price_rub,
        "price_native": price_native,
        "currency": currency,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "delivery_type": classify_delivery_type(title, content_type_id=content_type_id, description=description),
        "content_type_id": content_type_id,
        "region": extract_region(title),
        "in_stock": in_stock,
        "is_preorder": bool(data.get("is_preorder")),
        "instant_delivery": bool(data.get("autoselling")),
        "rating": rating,
        "sales_count": sales_count,
        "good_feedback": good_feedback,
        "bad_feedback": bad_feedback,
        "seller_name": seller_name,
        "seller_id": seller_id,
        "seller_rating": seller_rating,
        "category_path": _extract_category_path(category),
        "edition_options": _extract_options(data.get("options")),
        "description": description,
        "additional_info": additional_info,
        "url": product_url(product_id, data.get("url")),
        "image": image_url(data.get("images")),
        "parser_warnings": price_warnings,
    }


def looks_like_challenge(body: str) -> bool:
    """True when a non-JSON response looks like an anti-bot or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
