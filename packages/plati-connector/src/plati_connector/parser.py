"""Pure parsing and validation logic for Plati.market / Digiseller catalog payloads.

Zero network calls, zero I/O, zero async code — every function takes raw strings
or decoded JSON structures and returns normalized dicts/primitives so offline
tests exercise the exact production parser against real live captures.

Key upstream truths verified live on api.digiseller.com / plati.market (2026-12-04):
- ``plati.ru`` redirects to ``plati.market``; both domains are accepted as user
  input URLs, while fetch-only ``api.digiseller.com`` is strictly rejected in
  ``extract_product_id``.
- Digiseller returns string-typed ``id``, ``price``, and ``is_available`` on
  unit-priced top-up cards (``collection="unit"``) and numeric types on regular
  pin/gift cards (``collection="pins"``); coercion handles both consistently.
- Non-RUB quotes (e.g. ``currency="USD"`` or ``"EUR"``) populate ``price_native``
  + ``currency`` and leave ``price_rub=None`` — foreign amounts never enter
  ``price_rub`` (R-NO-FABRICATION).
- Unavailable items (``is_available == 0``) always clear ``price_rub``,
  ``price_native``, ``old_price_rub``, and ``discount_percent`` to ``None``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate Plati/Digiseller product IDs, URLs, currencies, delivery types, search and card payloads purely offline.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, re, urllib.parse, collections.abc, typing.
# LINKS: M-PLATI; M-KIT; M-RESILIENCE; R-PLATI-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/API_HOST/PAGE_HOSTS/FETCH_HOSTS: Strict host allowlist constants for plati.market, plati.ru, and api.digiseller.com.
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning.
# extract_product_id: Strictly validate bare numeric IDs or plati.market/plati.ru URLs (rejecting API hosts, non-standard ports, userinfo, control chars, bad dots).
# product_url: Build a canonical https://plati.market/itm/<slug>/<id> link checked against PAGE_HOSTS.
# image_url: Build a safe Digiseller CDN preview URL from validated photo/product metadata.
# clean_markup: Strip HTML/custom Digiseller tags into bounded plain text.
# normalize_currency: Canonicalize upstream currency codes (RUR -> RUB, etc.).
# classify_delivery_type: Detect digital delivery/access traps (rental, offline_activation, shared_account, key, gift, subscription, topup) honestly.
# extract_region: Extract explicit region qualifiers from listing titles without fabricating.
# parse_in_stock: Map upstream is_available (1/'1'/True -> True, 0/'0'/False -> False, else None).
# resolve_prices: Apply strict RUB vs non-RUB currency discipline and OOS promo clearing.
# parse_search_payload: Parse GET /api/cataloguer/front/products JSON envelope.
# parse_card_payload: Parse GET /api/products/<id>/data JSON envelope with strict product_id verification.
# looks_like_challenge: Detect anti-bot HTML walls in non-JSON bodies.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://plati.market"
API_HOST = "api.digiseller.com"
API_BASE = f"https://{API_HOST}"
PAGE_HOSTS: tuple[str, ...] = ("plati.market", "www.plati.market", "plati.ru", "www.plati.ru")
FETCH_HOSTS: tuple[str, ...] = (*PAGE_HOSTS, API_HOST)
_IMAGE_HOSTS: tuple[str, ...] = ("digiseller.mycdn.ink", "digiseller2.mycdn.ink")

SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("content.items[].product_id",),
    ("content.items[].name[].value",),
    ("content.items[].price",),
)

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_ITM_PATH_RE = re.compile(r"^/itm/(?:[a-zA-Z0-9._-]{1,220}/)?([1-9]\d{0,11})/?$")
_PAY_PATH_RE = re.compile(r"^/asp/pay\.asp$", re.IGNORECASE)
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,200}$")
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NBSP_RE = re.compile(r"&nbsp;?", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "checking your browser",
    "cf-browser-verification",
    "cf-challenge",
    "turnstile",
    "smartcaptcha",
    "qrator",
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
            r"(?i)(?:пополнен\w*|пополнить|top[- ]?up|баланс\w*\s+steam|steam\s+wallet|robux|робукс|v-?bucks|в-?бакс|карт[аы]\s+оплат|gift\s*card|подарочн\w*\s+карт)"
        ),
    ),
    ("gift", re.compile(r"(?i)(?:гифт\w*|\bgift\b|подарк\w*)")),
    ("key", re.compile(r"(?i)(?:ключ\w*|\bkey\b|cd[- ]?key|код\s+активац|activation\s+code|лиценз\w*)")),
    (
        "activation",
        re.compile(r"(?i)(?:на\s+ваш\s+акк\w*|for\s+your\s+account|покупка\s+на\s+акк\w*|без\s+входа|активац\w*)"),
    ),
    ("account", re.compile(r"(?i)(?:аккаунт\w*|\baccount\b|учетн\w*\s+запис)")),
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


def _strict_parse_page_url(raw: str, allowed_hosts: tuple[str, ...]) -> urllib.parse.SplitResult | None:
    """Strictly parse and validate a user-supplied URL against ``allowed_hosts`` and standard ports.

    Rejects control characters, backslashes, scheme-relative URLs, userinfo,
    leading/trailing/double dots in the host label, non-standard ports
    (https: None|443, http: None|80), and any host outside ``allowed_hosts``.
    """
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

    # Validate raw host syntax before lowercasing so trailing/leading/double dots fail closed.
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
    """Extract a validated positive numeric Plati product id from a bare id or plati.market/plati.ru URL.

    Strictly rejects foreign hosts, fetch-only API hosts (``api.digiseller.com``),
    userinfo, control characters, malformed host dots, non-standard ports, and traversal.
    """
    if not isinstance(product_id_or_url, str) or _has_control_chars(product_id_or_url):
        return None
    raw = product_id_or_url.strip()
    if not raw:
        return None
    if _BARE_ID_RE.fullmatch(raw):
        return raw

    parts = _strict_parse_page_url(raw, PAGE_HOSTS)
    if parts is None:
        return None

    match = _ITM_PATH_RE.fullmatch(parts.path)
    if match:
        return match.group(1)

    if _PAY_PATH_RE.fullmatch(parts.path):
        qs = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
        id_vals = qs.get("id_d") or qs.get("ID_D") or []
        if len(id_vals) == 1 and _BARE_ID_RE.fullmatch(id_vals[0].strip()):
            return id_vals[0].strip()

    return None


def product_url(product_id: str, slug: object = None) -> str:
    """Build a canonical product URL confined to ``PAGE_HOSTS`` (R-OUTPUT-PAGE-URLS)."""
    pid = (product_id or "").strip()
    if not _BARE_ID_RE.fullmatch(pid):
        return ""
    clean_slug = slug.strip().strip("/") if isinstance(slug, str) else ""
    rel = f"/itm/{clean_slug}/{pid}" if clean_slug and _SLUG_RE.fullmatch(clean_slug) else f"/itm/{pid}"
    return page_link(rel, SITE_BASE, PAGE_HOSTS)


def image_url(product_id: str, *, raw_url: object = None, ticks: object = None, images_count: object = None) -> str:
    """Build a safe Digiseller CDN preview URL, rejecting unexpected hosts/schemes."""
    if isinstance(raw_url, str) and raw_url.strip():
        candidate = raw_url.strip()
        if candidate.startswith("//"):
            candidate = "https:" + candidate
        parsed = _strict_parse_page_url(candidate, _IMAGE_HOSTS)
        if parsed is not None and parsed.scheme.lower() == "https":
            return urllib.parse.urlunsplit(parsed)
    count = R.coerce_int(images_count)
    if count is not None and count <= 0:
        return ""
    pid = (product_id or "").strip()
    if not _BARE_ID_RE.fullmatch(pid):
        return ""
    suffix = ""
    tick_val = R.coerce_int(ticks)
    if tick_val is not None and tick_val > 0:
        suffix = f"&dc={tick_val}"
    return f"https://digiseller.mycdn.ink/imgwebp.ashx?id_d={pid}&w=328&h=328{suffix}"


def clean_markup(value: object, *, max_chars: int = _MAX_DESCRIPTION_CHARS) -> str:
    """Strip HTML / Digiseller tags and collapse whitespace into bounded plain text."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _NBSP_RE.sub(" ", value)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        return text[: max_chars - 3].rstrip() + "..."
    return text


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_CURRENCY_DELIVERY_STOCK
def normalize_currency(raw_currency: object) -> str | None:
    """Normalize upstream currency identifiers (e.g. 'RUR'/'₽' -> 'RUB', 'USD' -> 'USD')."""
    if not isinstance(raw_currency, str):
        return None
    token = raw_currency.strip().upper()
    if not token:
        return None
    mapping = {
        "RUR": "RUB",
        "RUB": "RUB",
        "₽": "RUB",
        "РУБ": "RUB",
        "РУБ.": "RUB",
        "USD": "USD",
        "$": "USD",
        "WMZ": "USD",
        "EUR": "EUR",
        "€": "EUR",
        "WME": "EUR",
        "UAH": "UAH",
        "₴": "UAH",
        "KZT": "KZT",
        "₸": "KZT",
    }
    if token in mapping:
        return mapping[token]
    return token if _ISO_CURRENCY_RE.fullmatch(token) else None


def classify_delivery_type(title: str, *, description: str = "", collection: str = "") -> str | None:
    """Classify digital delivery/access type honestly: check non-negated traps in title, then description, before benign cues."""
    clean_title = _NEGATED_TRAP_RE.sub(" ", title)
    clean_desc = _NEGATED_TRAP_RE.sub(" ", description[:_MAX_DESCRIPTION_CHARS]) if description else ""

    for label, pattern in _TRAP_PATTERNS:
        if pattern.search(clean_title):
            return label
    if clean_desc:
        for label, pattern in _TRAP_PATTERNS:
            if pattern.search(clean_desc):
                return label

    if collection.strip().lower() == "unit":
        return "topup"
    for label, pattern in _GENERAL_DELIVERY_PATTERNS:
        if pattern.search(clean_title):
            return label
    if clean_desc:
        for label, pattern in _GENERAL_DELIVERY_PATTERNS:
            if pattern.search(clean_desc):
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


def parse_in_stock(raw_available: object) -> bool | None:
    """Map Digiseller ``is_available`` (1/'1'/True -> True, 0/'0'/False -> False, else None)."""
    if raw_available is None:
        return None
    if isinstance(raw_available, bool):
        return raw_available
    if isinstance(raw_available, int):
        if raw_available == 1:
            return True
        if raw_available == 0:
            return False
        return None
    if isinstance(raw_available, str):
        stripped = raw_available.strip().lower()
        if stripped in {"1", "true"}:
            return True
        if stripped in {"0", "false"}:
            return False
    return None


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
# PURPOSE: Separate genuine RUB prices from non-RUB native prices and clear promo fields when out of stock.
# INPUTS: Raw price, raw old price, raw discount_percent, raw currency, and parsed in_stock flag.
# OUTPUTS: (price_rub, price_native, currency, old_price_rub, discount_percent, warnings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: resolve_prices
def resolve_prices(
    raw_price: object,
    *,
    raw_old_price: object = None,
    raw_discount_percent: object = None,
    raw_currency: object = None,
    in_stock: bool | None = None,
) -> tuple[float | None, float | None, str | None, float | None, int | None, list[str]]:
    """Resolve price_rub / price_native / currency without ever leaking foreign amounts into price_rub."""
    currency = normalize_currency(raw_currency)
    if in_stock is False:
        return None, None, currency, None, None, []

    warnings: list[str] = []
    amount = R.coerce_price(raw_price)
    if _is_nonempty_unparsed(raw_price, amount):
        warnings.append(f"price_unparseable: raw price {raw_price!r} refused")

    old_amount = R.coerce_price(raw_old_price)
    if _is_nonempty_unparsed(raw_old_price, old_amount):
        warnings.append(f"price_unparseable: raw old price {raw_old_price!r} refused")

    if amount is None:
        return None, None, currency, None, None, warnings

    rounded = round(amount, 2)
    if currency is None:
        warnings.append("currency_missing: upstream price omitted currency code — refused to assume RUB")
        return None, None, None, None, None, warnings

    if currency != "RUB":
        # Non-RUB quote: NEVER populate price_rub or old_price_rub.
        disc_pct: int | None = None
        if old_amount is not None and old_amount > amount:
            pct = round((1.0 - amount / old_amount) * 100)
            disc_pct = pct if 0 < pct < 100 else None
        else:
            raw_pct = R.coerce_int(raw_discount_percent)
            if raw_pct is not None and 0 < raw_pct < 100 and old_amount is not None and old_amount > amount:
                disc_pct = raw_pct
        return None, rounded, currency, None, disc_pct, warnings

    old_rub: float | None = None
    disc_rub: int | None = None
    if old_amount is not None and old_amount > amount:
        old_rub = round(old_amount, 2)
        raw_pct = R.coerce_int(raw_discount_percent)
        if raw_pct is not None and 0 < raw_pct < 100:
            disc_rub = raw_pct
        else:
            pct = round((1.0 - amount / old_amount) * 100)
            disc_rub = pct if 0 < pct < 100 else None

    return rounded, None, "RUB", old_rub, disc_rub, warnings


# END_BLOCK_CURRENCY_DELIVERY_STOCK


# START_BLOCK_PAYLOAD_PARSERS
def _pick_localized_name(raw_name: object) -> str:
    if isinstance(raw_name, str):
        return clean_markup(raw_name, max_chars=400)
    if isinstance(raw_name, list):
        ru_val = ""
        en_val = ""
        fallback = ""
        for entry in raw_name:
            if not isinstance(entry, Mapping):
                continue
            locale = str(entry.get("locale") or "").strip().lower()
            val = clean_markup(entry.get("value"), max_chars=400)
            if not val:
                continue
            if locale.startswith("ru") and not ru_val:
                ru_val = val
            elif locale.startswith("en") and not en_val:
                en_val = val
            elif not fallback:
                fallback = val
        return ru_val or en_val or fallback
    return ""


def _parse_search_item(raw: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    raw_id = R.coerce_int(raw.get("product_id"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""
    title = _pick_localized_name(raw.get("name"))
    in_stock = parse_in_stock(raw.get("is_available")) if "is_available" in raw else True

    price_rub, price_native, currency, old_price_rub, discount_percent, price_warnings = resolve_prices(
        raw.get("price"),
        raw_old_price=raw.get("price_before_discount"),
        raw_discount_percent=raw.get("discount_percent"),
        raw_currency=raw.get("currency"),
        in_stock=in_stock,
    )

    sales_count = R.coerce_int(raw.get("total_sales"))
    if sales_count is not None and sales_count < 0:
        sales_count = None

    seller_id_int = R.coerce_int(raw.get("seller_id"))
    seller_id = str(seller_id_int) if seller_id_int is not None and seller_id_int > 0 else ""
    seller_name = clean_markup(raw.get("seller_name"), max_chars=120)

    row = {
        "product_id": product_id,
        "title": title,
        "price_rub": price_rub,
        "price_native": price_native,
        "currency": currency,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "delivery_type": classify_delivery_type(title),
        "region": extract_region(title),
        "in_stock": in_stock,
        "sales_count": sales_count,
        "seller_name": seller_name,
        "seller_id": seller_id,
        "url": product_url(product_id, raw.get("name_url")),
        "image": image_url(
            product_id,
            ticks=raw.get("ticks_last_change"),
            images_count=raw.get("images_count"),
        ),
    }
    return row, price_warnings


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse Digiseller /api/cataloguer/front/products search JSON into normalized items and pagination metadata.
# INPUTS: Decoded JSON object from Digiseller cataloguer front products endpoint.
# OUTPUTS: Dict with items, total_available, has_next_page, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift (non-dict envelope, non-zero retval, missing items list).
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any) -> dict[str, Any]:
    """Parse ``GET /api/cataloguer/front/products`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"search payload must be a JSON object, got {type(payload).__name__}")
    retval = R.coerce_int(payload.get("retval"))
    if retval is not None and retval != 0:
        desc = clean_markup(payload.get("retdesc"), max_chars=200) or f"retval={retval}"
        raise ValueError(f"upstream search returned error retval={retval}: {desc}")
    content = payload.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("search payload is missing required 'content' object")
    raw_items = content.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("search payload is missing required 'content.items' list")

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    skipped = 0
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        row, row_warnings = _parse_search_item(entry)
        items.append(row)
        parser_warnings.extend(row_warnings)

    if skipped:
        parser_warnings.append(f"malformed_rows: skipped {skipped} non-object item(s) in content.items[]")
    if raw_items and not items:
        raise ValueError("every entry in search content.items[] was a non-object")
    if items and all(not (it["product_id"] or it["title"] or it["price_rub"] or it["price_native"]) for it in items):
        raise ValueError("search content.items[] carry no product_id, title, or price")

    total_available = R.coerce_int(content.get("total_count"))
    if total_available is not None and total_available < 0:
        total_available = None
    has_next = bool(content.get("has_next_page"))

    return {
        "items": items,
        "total_available": total_available,
        "has_next_page": has_next,
        "parser_warnings": parser_warnings,
    }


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
                is_def_raw = var.get("default")
                is_default = bool(is_def_raw) if isinstance(is_def_raw, bool) else str(is_def_raw).strip() == "1"
                variants.append({"label": vlabel, "price_modifier": mod, "is_default": is_default})
        groups.append({"label": label, "option_type": opt_type, "required": required, "variants": variants})
    return groups


def _extract_unit_desc(raw_product: Mapping[str, Any]) -> str:
    pu = raw_product.get("prices_unit")
    if isinstance(pu, Mapping):
        unit_cnt = pu.get("unit_cnt")
        unit_name = clean_markup(pu.get("unit_name"), max_chars=60)
        unit_amount = pu.get("unit_amount")
        unit_cur = normalize_currency(pu.get("unit_currency") or pu.get("unit_amount_desc"))
        if unit_cnt and unit_name and unit_amount and unit_cur:
            return f"{unit_cnt} {unit_name} = {unit_amount} {unit_cur}"
    units = raw_product.get("units")
    if isinstance(units, Mapping):
        desc = clean_markup(units.get("desc"), max_chars=80)
        if desc:
            return desc
    return ""


def _stat_count(stats: Mapping[str, Any], value_key: str, hidden_key: str) -> int | None:
    hidden = stats.get(hidden_key)
    is_hidden = hidden is True or hidden == 1 or str(hidden).strip() == "1"
    val = R.coerce_int(stats.get(value_key))
    if val is None or val < 0:
        return None
    if is_hidden and val == 0:
        return None
    return val


# START_CONTRACT: parse_card_payload
# PURPOSE: Parse Digiseller /api/products/<id>/data JSON and strictly verify requested product identity.
# INPUTS: Decoded JSON object and validated numeric requested_id.
# OUTPUTS: Dict with status ('ok' or 'not_found'), normalized card fields, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on missing required fields or product_id mismatch.
# END_CONTRACT: parse_card_payload
def parse_card_payload(payload: Any, *, requested_id: str) -> dict[str, Any]:
    """Parse ``GET /api/products/<id>/data`` JSON response."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"card payload must be a JSON object, got {type(payload).__name__}")
    retval = R.coerce_int(payload.get("retval"))
    if retval is not None and retval != 0:
        msg = clean_markup(payload.get("retdesc"), max_chars=200) or f"product {requested_id} not found"
        return {"status": "not_found", "message": msg}

    product = payload.get("product")
    if not isinstance(product, Mapping):
        raise ValueError("card payload is missing required 'product' object")

    raw_id = R.coerce_int(product.get("id"))
    product_id = str(raw_id) if raw_id is not None and raw_id > 0 else ""
    if not product_id:
        raise ValueError("card payload carries no valid numeric product id")
    if product_id != requested_id:
        raise ValueError(f"card id mismatch: requested {requested_id}, got {product_id}")

    title = clean_markup(product.get("name"), max_chars=400)
    if not title:
        raise ValueError(f"card payload for id={requested_id} carries no product title")

    in_stock = parse_in_stock(product.get("is_available"))
    price_rub, price_native, currency, old_price_rub, discount_percent, price_warnings = resolve_prices(
        product.get("price"),
        raw_old_price=product.get("price_before_discount"),
        raw_discount_percent=product.get("discount_percent"),
        raw_currency=product.get("currency"),
        in_stock=in_stock,
    )

    raw_stats = product.get("statistics")
    stats: Mapping[str, Any] = raw_stats if isinstance(raw_stats, Mapping) else {}
    sales_count = _stat_count(stats, "sales", "sales_hidden")
    good_feedback = _stat_count(stats, "good_reviews", "good_reviews_hidden")
    bad_feedback = _stat_count(stats, "bad_reviews", "bad_reviews_hidden")
    refunds_count = _stat_count(stats, "refunds", "refunds_hidden")

    raw_seller = product.get("seller")
    seller: Mapping[str, Any] = raw_seller if isinstance(raw_seller, Mapping) else {}
    seller_id_int = R.coerce_int(seller.get("id"))
    seller_id = str(seller_id_int) if seller_id_int is not None and seller_id_int > 0 else ""
    seller_name = clean_markup(seller.get("name"), max_chars=120)

    description = clean_markup(product.get("info"), max_chars=_MAX_DESCRIPTION_CHARS)
    additional_info = clean_markup(product.get("add_info"), max_chars=1_000)
    collection = str(product.get("collection") or "")
    delivery_type = classify_delivery_type(title, description=description, collection=collection)
    region = extract_region(title)

    raw_img: object = None
    preview_imgs = product.get("preview_imgs")
    if isinstance(preview_imgs, list) and preview_imgs and isinstance(preview_imgs[0], Mapping):
        raw_img = preview_imgs[0].get("url")

    card_url = page_link(product.get("card_url"), SITE_BASE, PAGE_HOSTS) or product_url(product_id)

    return {
        "status": "ok",
        "product_id": product_id,
        "title": title,
        "price_rub": price_rub,
        "price_native": price_native,
        "currency": currency,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "delivery_type": delivery_type,
        "region": region,
        "in_stock": in_stock,
        "sales_count": sales_count,
        "good_feedback": good_feedback,
        "bad_feedback": bad_feedback,
        "refunds_count": refunds_count,
        "seller_name": seller_name,
        "seller_id": seller_id,
        "unit_desc": _extract_unit_desc(product),
        "edition_options": _extract_options(product.get("options")),
        "description": description,
        "additional_info": additional_info,
        "url": card_url,
        "image": image_url(product_id, raw_url=raw_img),
        "parser_warnings": price_warnings,
    }


def looks_like_challenge(body: str) -> bool:
    """True when a non-JSON response looks like an anti-bot or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# END_BLOCK_PAYLOAD_PARSERS
