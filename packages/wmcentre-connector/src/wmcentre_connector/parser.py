"""Pure SSR HTML parsing and validation logic for WMCentre (wmcentre.net / wmcentre.su).

Zero network calls, zero I/O, zero async code — parses WMCentre's UTF-8 SSR
HTML using stdlib ``html.parser`` only so offline tests exercise the exact
production parser against real trimmed captures.

Key upstream truths verified live on wmcentre.net / wmcentre.su (2026-12-04):
- ``wmcentre.net`` redirects (302) to ``wmcentre.su``; both domains are accepted
  in ``extract_product_id``, while canonical output links use ``https://wmcentre.su``.
- ``GET /search?searchstr=<query>`` issues a 301 redirect to ``/products/<slug>``
  (and page N>1 sits at ``/products/<slug>-p<N>``).
- Empty searches return HTTP 200 with ``<div class="product_end">Не найдено ни
  одного товара, соответствующего Вашему запросу.`` — an explicit empty banner.
- Cards carry ``<article class="node" itemscope itemtype="http://schema.org/Product">``
  followed by a sibling ``<div class="views_game recommend">`` ("Похожие товары").
  Parsing is strictly scoped to ``<article class="node">`` (plus aggregate
  ``.good_st`` / ``.bad_st`` counters) so recommendation tiles never contaminate
  the card's title, price, or seller.
- Qualitative sales text like ``менее 10`` leaves ``sales_count=None`` (preserving
  ``sales_label="менее 10"``) rather than fabricating a guess; ``100+`` reports
  lower-bound ``sales_count=100``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse and validate WMCentre IDs, URLs, redirects, search HTML, and card HTML purely offline.
# SCOPE: Pure deterministic HTML/URL parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, html.parser, re, urllib.parse, typing.
# LINKS: M-WMCENTRE; M-KIT; M-RESILIENCE; R-WMCENTRE-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/FETCH_HOST/PAGE_HOSTS/FETCH_HOSTS: Strict host allowlist constants for wmcentre.su and wmcentre.net.
# extract_product_id: Strictly validate bare numeric IDs or wmcentre.net/wmcentre.su item URLs.
# validate_same_host_redirect: Resolve and strictly validate a 301/302 Location target on wmcentre.su.
# build_paged_products_url: Append -p<N> cleanly onto a validated /products/<slug> URL.
# parse_sales_indicator: Parse unambiguous integer / '100+' counts while leaving 'менее 10' as None.
# parse_price_display: Parse visible price text with strict RUB vs USD/EUR currency separation.
# classify_delivery_type/extract_region: Detect digital traps and explicit regions honestly.
# parse_search_html: Parse WMCentre search HTML strictly inside .content_views (excluding .recommend).
# parse_card_html: Parse WMCentre card HTML strictly inside <article class="node"> with SKU identity check.
# looks_like_challenge: Detect anti-bot HTML walls (DDoS-Guard / Cloudflare / SmartCaptcha / etc.).
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://wmcentre.su"
FETCH_HOST = "wmcentre.su"
PAGE_HOSTS: tuple[str, ...] = ("wmcentre.net", "www.wmcentre.net", "wmcentre.su", "www.wmcentre.su")
FETCH_HOSTS: tuple[str, ...] = ("wmcentre.su", "www.wmcentre.su", "wmcentre.net", "www.wmcentre.net")
_REDIRECT_HOSTS: tuple[str, ...] = ("wmcentre.su", "www.wmcentre.su")
_IMAGE_HOSTS: tuple[str, ...] = ("digiseller.mycdn.ink", "digiseller2.mycdn.ink", "wmcentre.su", "www.wmcentre.su")

_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_ITEM_PATH_RE = re.compile(r"^(?:/en)?/item/(?:[a-zA-Z0-9._-]{1,220}-)?([1-9]\d{0,11})/?$")
_LEGACY_DES_RE = re.compile(r"^/des\.php$", re.IGNORECASE)
_PRODUCTS_PATH_RE = re.compile(r"^(/products/[^?#]+?)(?:-p\d+)?/?$")
_TOTAL_HEADER_RE = re.compile(r"Товары\s*\(\s*([\d\s\u00a0]+)\s*\)", re.IGNORECASE)
_PAGER_PAGE_RE = re.compile(r"-p([1-9]\d{0,4})/?$")
_PLUS_COUNT_RE = re.compile(r"^(\d[\d\s\u00a0]*)\+$")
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

_EMPTY_SEARCH_MARKERS: tuple[str, ...] = (
    "не найдено ни одного товара",
    "ничего не найдено",
)

_OOS_CARD_MARKERS: tuple[str, ...] = (
    "товар закончился",
    "нет в наличии",
    "продажа товара приостановлена",
    "товар временно отсутствует",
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
            r"(?i)(?:пополнен\w*|пополнить|top[- ]?up|баланс\w*\s+steam|steam\s+wallet|robux|робукс|v-?bucks|в-?бакс|карт[аы]\s+оплат|gift\s*card)"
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
_VOID_TAGS: frozenset[str] = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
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
    """Extract a validated numeric WMCentre item id from a bare id or wmcentre.net/wmcentre.su URL.

    Strictly rejects foreign hosts, userinfo, control chars, trailing/leading/double host dots,
    non-standard ports, and traversal paths.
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

    match = _ITEM_PATH_RE.fullmatch(parts.path)
    if match:
        return match.group(1)

    if _LEGACY_DES_RE.fullmatch(parts.path):
        qs = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
        id_vals = qs.get("idd") or qs.get("id_d") or []
        if len(id_vals) == 1 and _BARE_ID_RE.fullmatch(id_vals[0].strip()):
            return id_vals[0].strip()

    return None


def validate_same_host_redirect(location: str | None) -> str | None:
    """Resolve and strictly validate a WMCentre 301/302 Location header onto ``wmcentre.su``."""
    if not isinstance(location, str) or not location.strip() or _has_control_chars(location):
        return None
    raw = location.strip()
    if "\\" in raw or raw.startswith("//"):
        return None
    candidate = f"{SITE_BASE}{raw}" if raw.startswith("/") else raw
    parsed = _strict_parse_url(candidate, _REDIRECT_HOSTS)
    if parsed is None or parsed.scheme.lower() != "https":
        return None
    return urllib.parse.urlunsplit(parsed)


def build_paged_products_url(canonical_url: str, page: int) -> str:
    """Append ``-p<page>`` to a validated ``/products/<slug>`` URL when ``page > 1``."""
    if page <= 1:
        return canonical_url
    parsed = _strict_parse_url(canonical_url, _REDIRECT_HOSTS)
    if parsed is None:
        return canonical_url
    match = _PRODUCTS_PATH_RE.fullmatch(parsed.path)
    if not match:
        return canonical_url
    base_path = match.group(1).rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}-p{page}", parsed.query, ""))


def image_url(raw_src: object) -> str:
    """Keep a validated HTTPS image URL on Digiseller CDN or wmcentre.su, else empty."""
    if not isinstance(raw_src, str) or not raw_src.strip():
        return ""
    candidate = raw_src.strip()
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate.startswith("/"):
        candidate = SITE_BASE + candidate
    parsed = _strict_parse_url(candidate, _IMAGE_HOSTS)
    if parsed is None or parsed.scheme.lower() != "https":
        return ""
    return urllib.parse.urlunsplit(parsed)


def clean_text(value: object, *, max_chars: int = _MAX_DESCRIPTION_CHARS) -> str:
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


# END_BLOCK_INPUT_AND_LINKS


# START_BLOCK_CURRENCY_DELIVERY_STOCK
def parse_sales_indicator(raw: str) -> tuple[int | None, str]:
    """Parse WMCentre sales text ('100+' -> 100, '42' -> 42, 'менее 10' -> None)."""
    label = clean_text(raw, max_chars=80)
    if not label:
        return None, ""
    if "менее" in label.lower() or "less" in label.lower():
        return None, label
    plus_match = _PLUS_COUNT_RE.fullmatch(label)
    if plus_match:
        val = R.coerce_int(plus_match.group(1))
        return (val if val is not None and val >= 0 else None), label
    val = R.coerce_int(label)
    return (val if val is not None and val >= 0 else None), label


def detect_currency(text: str, explicit_currency: str | None = None) -> str | None:
    """Detect currency strictly from visible glyph/code in ``text`` first, then explicit ISO fallback."""
    low = text.lower()
    if "₽" in text or "руб" in low or re.search(r"\b(?:rub|rur)\b", low):
        return "RUB"
    if "$" in text or re.search(r"\busd\b", low):
        return "USD"
    if "€" in text or re.search(r"\beur\b", low):
        return "EUR"
    if "₴" in text or re.search(r"\buah\b", low):
        return "UAH"
    if "₸" in text or re.search(r"\bkzt\b", low):
        return "KZT"
    if explicit_currency:
        tok = explicit_currency.strip().upper()
        if tok in {"RUB", "RUR"}:
            return "RUB"
        if tok in {"USD", "EUR", "UAH", "KZT"}:
            return tok
    return None


# START_CONTRACT: parse_price_display
# PURPOSE: Parse visible price text with strict RUB vs non-RUB separation and OOS clearing.
# INPUTS: Visible price text, optional old-price text, optional explicit currency, and in_stock flag.
# OUTPUTS: (price_rub, price_native, currency, old_price_rub, discount_percent, warnings).
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_price_display
def parse_price_display(
    raw_price_text: str,
    *,
    raw_old_price_text: str = "",
    explicit_currency: str | None = None,
    in_stock: bool | None = None,
) -> tuple[float | None, float | None, str | None, float | None, int | None, list[str]]:
    """Parse WMCentre visible price text without ever leaking foreign amounts into ``price_rub``."""
    cleaned = re.sub(r"(?i)\bцена\s*:\s*", "", clean_text(raw_price_text, max_chars=120)).strip()
    currency = detect_currency(cleaned, explicit_currency)
    if in_stock is False:
        return None, None, currency, None, None, []

    warnings: list[str] = []
    if not cleaned:
        return None, None, currency, None, None, warnings

    amount = R.coerce_price(cleaned)
    if amount is None:
        if cleaned not in {"0", "0 ₽", "0.0"}:
            warnings.append(f"price_unparseable: visible price {cleaned!r} refused")
        return None, None, currency, None, None, warnings

    if currency is None:
        warnings.append(f"currency_missing: visible price {cleaned!r} has no currency glyph")
        return None, None, None, None, None, warnings

    rounded = round(amount, 2)
    if currency != "RUB":
        return None, rounded, currency, None, None, warnings

    old_price_rub: float | None = None
    discount_percent: int | None = None
    old_cleaned = re.sub(r"(?i)\bцена\s*:\s*", "", clean_text(raw_old_price_text, max_chars=120)).strip()
    if old_cleaned:
        old_cur = detect_currency(old_cleaned)
        if old_cur in (None, "RUB"):
            old_val = R.coerce_price(old_cleaned)
            if old_val is not None and old_val > rounded:
                old_price_rub = round(old_val, 2)
                pct = round((1.0 - rounded / old_price_rub) * 100)
                discount_percent = pct if 0 < pct < 100 else None

    return rounded, None, "RUB", old_price_rub, discount_percent, warnings


def classify_delivery_type(title: str, *, category_path: list[str] | None = None, description: str = "") -> str | None:
    """Detect delivery/access type honestly: check non-negated traps in title, then category/description, before benign cues."""
    clean_title = _NEGATED_TRAP_RE.sub(" ", title)
    clean_cat = _NEGATED_TRAP_RE.sub(" ", " ".join(category_path)) if category_path else ""
    clean_desc = _NEGATED_TRAP_RE.sub(" ", description[:_MAX_DESCRIPTION_CHARS]) if description else ""

    for label, pattern in _TRAP_PATTERNS:
        if pattern.search(clean_title):
            return label
    if clean_cat:
        for label, pattern in _TRAP_PATTERNS:
            if pattern.search(clean_cat):
                return label
    if clean_desc:
        for label, pattern in _TRAP_PATTERNS:
            if pattern.search(clean_desc):
                return label

    for label, pattern in _GENERAL_DELIVERY_PATTERNS:
        if pattern.search(clean_title):
            return label
    if clean_cat:
        for label, pattern in _GENERAL_DELIVERY_PATTERNS:
            if pattern.search(clean_cat):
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


# END_BLOCK_CURRENCY_DELIVERY_STOCK


# START_BLOCK_HTML_PARSERS
def _classes(attrs: dict[str, str | None]) -> set[str]:
    raw = attrs.get("class") or ""
    return {tok for tok in raw.split() if tok}


class _SearchHtmlParser(HTMLParser):
    """Stream WMCentre search HTML strictly inside ``.content_views`` (ignoring ``.recommend``)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, Any]] = []
        self.total_header_text = ""
        self.empty_banner_text = ""
        self.pager_hrefs: list[str] = []

        self._depth = 0
        self._recommend_depth: int | None = None
        self._views_header_depth: int | None = None
        self._product_end_depth: int | None = None
        self._pager_depth: int | None = None
        self._content_views_depth: int | None = None

        self._row_depth: int | None = None
        self._row: dict[str, Any] | None = None
        self._price_depth: int | None = None
        self._price_parts: list[str] = []
        self._old_price_depth: int | None = None
        self._old_price_parts: list[str] = []
        self._field_depth: int | None = None
        self._field_name: str | None = None
        self._fild_label = ""
        self._capture_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        is_void = tag_l in _VOID_TAGS
        if not is_void:
            self._depth += 1
        attrs = dict(attrs_list)
        cls = _classes(attrs)

        if "recommend" in cls and self._recommend_depth is None:
            if not is_void:
                self._recommend_depth = self._depth
            return
        if self._recommend_depth is not None:
            return

        if "views_header" in cls and self._views_header_depth is None and not is_void:
            self._views_header_depth = self._depth
        elif "product_end" in cls and self._product_end_depth is None and not is_void:
            self._product_end_depth = self._depth
        elif "pager" in cls and self._pager_depth is None and not is_void:
            self._pager_depth = self._depth
        elif "content_views" in cls and self._content_views_depth is None and not is_void:
            self._content_views_depth = self._depth
            return

        if self._pager_depth is not None and tag_l == "a" and attrs.get("href"):
            self.pager_hrefs.append(attrs["href"] or "")
            return

        if self._content_views_depth is None:
            return

        if self._row_depth is None and tag_l == "div" and "row" in cls:
            self._row_depth = self._depth
            self._row = {
                "href": "",
                "title": "",
                "image": "",
                "path_parts": [],
                "seller_name": "",
                "sales_raw": "",
                "price_raw": "",
                "old_price_raw": "",
            }
            return

        if self._row is None:
            return

        if self._old_price_depth is not None:
            return
        if (tag_l in {"s", "del"} or "old_price" in cls) and not is_void:
            self._old_price_depth = self._depth
            self._old_price_parts = []
            return
        if self._price_depth is not None:
            return
        if tag_l == "div" and "price" in cls and not is_void:
            self._price_depth = self._depth
            self._price_parts = []
            return

        if tag_l == "a" and "name_game" in cls:
            self._row["href"] = attrs.get("href") or ""
            self._start_field("title")
        elif tag_l == "img" and not self._row["image"] and attrs.get("src"):
            self._row["image"] = attrs["src"] or ""
        elif tag_l == "div" and "path_product" in cls:
            self._start_field("path")
        elif tag_l == "div" and "fild" in cls:
            self._fild_label = ""
        elif tag_l == "div" and "label" in cls and self._field_name is None:
            self._start_field("fild_label")
        elif tag_l == "a" and (attrs.get("href") or "").startswith("/seller/"):
            self._start_field("seller_name")
        elif tag_l == "div" and "value" in cls and "продано" in self._fild_label.lower():
            self._start_field("sales_raw")

    def _start_field(self, name: str) -> None:
        self._field_depth = self._depth
        self._field_name = name
        self._capture_parts = []

    def handle_data(self, data: str) -> None:
        if self._recommend_depth is not None:
            return
        if self._views_header_depth is not None:
            self.total_header_text += data
        if self._product_end_depth is not None:
            self.empty_banner_text += data
        if self._old_price_depth is not None:
            self._old_price_parts.append(data)
            return
        if self._price_depth is not None:
            self._price_parts.append(data)
            return
        if self._field_name is not None:
            self._capture_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _VOID_TAGS:
            return
        if self._recommend_depth is not None:
            if self._depth == self._recommend_depth:
                self._recommend_depth = None
            self._depth = max(0, self._depth - 1)
            return

        if self._old_price_depth is not None and self._depth == self._old_price_depth:
            if self._row is not None:
                text = _WS_RE.sub(" ", "".join(self._old_price_parts)).strip()
                if text and not self._row["old_price_raw"]:
                    self._row["old_price_raw"] = text
            self._old_price_depth = None
            self._old_price_parts = []

        if self._price_depth is not None and self._depth == self._price_depth:
            if self._row is not None:
                text = _WS_RE.sub(" ", "".join(self._price_parts)).strip()
                if text and not self._row["price_raw"]:
                    self._row["price_raw"] = text
            self._price_depth = None
            self._price_parts = []

        if self._field_depth is not None and self._depth == self._field_depth and self._row is not None:
            text = _WS_RE.sub(" ", "".join(self._capture_parts)).strip()
            fname = self._field_name
            if fname == "title":
                self._row["title"] = text
            elif fname == "path":
                cleaned = re.sub(r"(?i)^раздел\s*:\s*", "", text)
                self._row["path_parts"] = [p.strip() for p in cleaned.split("\\") if p.strip()]
            elif fname == "fild_label":
                self._fild_label = text
            elif fname == "seller_name":
                self._row["seller_name"] = text
            elif fname == "sales_raw":
                self._row["sales_raw"] = text
            self._field_depth = None
            self._field_name = None
            self._capture_parts = []

        if self._row_depth is not None and self._depth == self._row_depth:
            if self._row is not None:
                self.items.append(self._row)
            self._row_depth = None
            self._row = None
            self._price_depth = None
            self._price_parts = []
            self._old_price_depth = None
            self._old_price_parts = []
            self._field_depth = None
            self._field_name = None
            self._capture_parts = []

        if self._content_views_depth is not None and self._depth == self._content_views_depth:
            self._content_views_depth = None
        if self._views_header_depth is not None and self._depth == self._views_header_depth:
            self._views_header_depth = None
        if self._product_end_depth is not None and self._depth == self._product_end_depth:
            self._product_end_depth = None
        if self._pager_depth is not None and self._depth == self._pager_depth:
            self._pager_depth = None

        self._depth = max(0, self._depth - 1)


class _CardHtmlParser(HTMLParser):
    """Stream WMCentre card HTML strictly inside ``<article class='node'>`` plus aggregate review counters."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found_article = False
        self.title = ""
        self.sku = ""
        self.form_id = ""
        self.meta_price = ""
        self.meta_currency = ""
        self.availability_href = ""
        self.canonical_href = ""
        self.image_href = ""
        self.updated_at = ""
        self.visible_price = ""
        self.visible_old_price = ""
        self.seller_name = ""
        self.description = ""
        self.stats: dict[str, str] = {}
        self.good_feedback_raw = ""
        self.bad_feedback_raw = ""
        self.oos_banner_text = ""

        self._depth = 0
        self._article_depth: int | None = None
        self._basket_depth: int | None = None
        self._price_block_depth: int | None = None
        self._price_label_depth: int | None = None
        self._vis_price_depth: int | None = None
        self._vis_price_parts: list[str] = []
        self._vis_old_price_depth: int | None = None
        self._vis_old_price_parts: list[str] = []
        self._price_block_parts: list[str] = []
        self._desc_depth: int | None = None
        self._desc_parts: list[str] = []
        self._seller_depth: int | None = None
        self._recommend_depth: int | None = None

        self._field_depth: int | None = None
        self._field_name: str | None = None
        self._fild_label = ""
        self._capture_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        is_void = tag_l in _VOID_TAGS
        if not is_void:
            self._depth += 1
        attrs = dict(attrs_list)
        cls = _classes(attrs)

        if "recommend" in cls and self._recommend_depth is None:
            if not is_void:
                self._recommend_depth = self._depth
            return
        if self._recommend_depth is not None:
            return

        if self._desc_depth is not None:
            if tag_l in {"br", "p", "div", "li"}:
                self._desc_parts.append(" ")
            return

        # Aggregate review summary counters live outside <article> in WMCentre's layout.
        if tag_l == "div" and "good_st" in cls and self._field_name is None:
            self._start_field("good_st")
            return
        if tag_l == "div" and "bad_st" in cls and self._field_name is None:
            self._start_field("bad_st")
            return

        if tag_l == "article" and "node" in cls and self._article_depth is None:
            self.found_article = True
            self._article_depth = self._depth
            return

        if self._article_depth is None:
            return

        if self._price_block_depth is not None:
            if self._vis_old_price_depth is not None:
                return
            if (tag_l in {"s", "del"} or "old_price" in cls) and not is_void:
                self._vis_old_price_depth = self._depth
                self._vis_old_price_parts = []
                return
            if tag_l == "div" and "label" in cls and self._price_label_depth is None and not is_void:
                self._price_label_depth = self._depth
                return
            if tag_l == "div" and "value" in cls and self._vis_price_depth is None and not is_void:
                self._vis_price_depth = self._depth
                self._vis_price_parts = []
                return
            return

        itemprop = (attrs.get("itemprop") or "").strip().lower()
        if tag_l == "meta":
            content = (attrs.get("content") or "").strip()
            if itemprop == "sku" and content:
                self.sku = content
            elif itemprop == "price" and content:
                self.meta_price = content
            elif itemprop == "pricecurrency" and content:
                self.meta_currency = content
        elif tag_l == "link":
            href = (attrs.get("href") or "").strip()
            if itemprop == "availability" and href:
                self.availability_href = href
            elif itemprop == "url" and href:
                self.canonical_href = href
            elif itemprop == "image" and href:
                self.image_href = href
        elif tag_l == "input" and attrs.get("name") == "id_d" and attrs.get("value"):
            self.form_id = (attrs["value"] or "").strip()
        elif tag_l == "h1" and (itemprop == "name" or not self.title):
            self._start_field("title")
        elif itemprop == "productiondate":
            self.updated_at = (attrs.get("content") or "").strip()
            if not self.updated_at and not is_void:
                self._start_field("updated_at")
        elif itemprop == "description" and not is_void and self._desc_depth is None:
            self._desc_depth = self._depth
            self._desc_parts = []
        elif tag_l == "div" and "product_end" in cls:
            self._start_field("oos_banner")
        elif tag_l == "div" and "basket_block" in cls and self._basket_depth is None:
            self._basket_depth = self._depth
        elif tag_l == "div" and "seller" in cls and self._seller_depth is None:
            self._seller_depth = self._depth
        elif self._basket_depth is not None and tag_l == "div" and "price" in cls and self._price_block_depth is None:
            self._price_block_depth = self._depth
            self._price_block_parts = []
        elif self._seller_depth is not None and tag_l == "a" and (attrs.get("href") or "").startswith("/seller/"):
            if not self.seller_name:
                self._start_field("seller_name")
        elif tag_l == "div" and "fild" in cls:
            self._fild_label = ""
        elif tag_l == "div" and "label" in cls and self._field_name is None:
            self._start_field("fild_label")
        elif tag_l == "div" and "value" in cls and self._fild_label and self._price_block_depth is None:
            self._start_field("fild_value")

    def _start_field(self, name: str) -> None:
        self._field_depth = self._depth
        self._field_name = name
        self._capture_parts = []

    def handle_data(self, data: str) -> None:
        if self._recommend_depth is not None:
            return
        if self._desc_depth is not None:
            self._desc_parts.append(data)
            return
        if self._vis_old_price_depth is not None:
            self._vis_old_price_parts.append(data)
            return
        if self._vis_price_depth is not None:
            self._vis_price_parts.append(data)
            return
        if self._price_block_depth is not None:
            if self._price_label_depth is None:
                self._price_block_parts.append(data)
            return
        if self._field_name is not None:
            self._capture_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _VOID_TAGS:
            return
        if self._recommend_depth is not None:
            if self._depth == self._recommend_depth:
                self._recommend_depth = None
            self._depth = max(0, self._depth - 1)
            return

        if self._desc_depth is not None:
            if self._depth == self._desc_depth:
                self.description = _WS_RE.sub(" ", "".join(self._desc_parts)).strip()
                self._desc_depth = None
                self._desc_parts = []
            self._depth = max(0, self._depth - 1)
            return

        if self._vis_old_price_depth is not None and self._depth == self._vis_old_price_depth:
            text = _WS_RE.sub(" ", "".join(self._vis_old_price_parts)).strip()
            if text and not self.visible_old_price:
                self.visible_old_price = text
            self._vis_old_price_depth = None
            self._vis_old_price_parts = []

        if self._vis_price_depth is not None and self._depth == self._vis_price_depth:
            text = _WS_RE.sub(" ", "".join(self._vis_price_parts)).strip()
            if text and not self.visible_price:
                self.visible_price = text
            self._vis_price_depth = None
            self._vis_price_parts = []

        if self._price_label_depth is not None and self._depth == self._price_label_depth:
            self._price_label_depth = None

        if self._field_depth is not None and self._depth == self._field_depth:
            text = _WS_RE.sub(" ", "".join(self._capture_parts)).strip()
            fname = self._field_name
            if fname == "title":
                self.title = text
            elif fname == "updated_at":
                self.updated_at = text
            elif fname == "oos_banner":
                self.oos_banner_text = text
            elif fname == "seller_name":
                self.seller_name = text
            elif fname == "fild_label":
                self._fild_label = text.rstrip(":").strip().lower()
            elif fname == "fild_value":
                if self._fild_label and self._fild_label not in self.stats:
                    self.stats[self._fild_label] = text
            elif fname == "good_st":
                self.good_feedback_raw = text
            elif fname == "bad_st":
                self.bad_feedback_raw = text
            self._field_depth = None
            self._field_name = None
            self._capture_parts = []

        if self._price_block_depth is not None and self._depth == self._price_block_depth:
            if not self.visible_price:
                fallback = _WS_RE.sub(" ", "".join(self._price_block_parts)).strip()
                if fallback:
                    self.visible_price = fallback
            self._price_block_depth = None
            self._price_block_parts = []
            self._price_label_depth = None
            self._vis_price_depth = None
            self._vis_price_parts = []
            self._vis_old_price_depth = None
            self._vis_old_price_parts = []
        if self._basket_depth is not None and self._depth == self._basket_depth:
            self._basket_depth = None
        if self._seller_depth is not None and self._depth == self._seller_depth:
            self._seller_depth = None
        if self._article_depth is not None and self._depth == self._article_depth:
            self._article_depth = None

        self._depth = max(0, self._depth - 1)


def looks_like_challenge(body: str) -> bool:
    """True when HTML looks like an anti-bot or WAF challenge wall."""
    if not isinstance(body, str) or not body.strip():
        return False
    lower = body[:16_000].lower()
    return any(marker in lower for marker in _CHALLENGE_MARKERS)


# START_CONTRACT: parse_search_html
# PURPOSE: Parse WMCentre search/products HTML into normalized items, total count, and pagination truth.
# INPUTS: Raw HTML string and 1-based current page number.
# OUTPUTS: Dict with status ('ok'|'empty'|'challenge'), items, total_available, has_next_page, parser_warnings.
# SIDE_EFFECTS: Raises ValueError on structural drift (no rows and no positive empty banner).
# END_CONTRACT: parse_search_html
def parse_search_html(html_text: str, *, page: int = 1) -> dict[str, Any]:
    """Parse WMCentre ``/products/<slug>`` SSR HTML."""
    if not isinstance(html_text, str) or not html_text.strip():
        raise ValueError("search HTML is empty")
    if looks_like_challenge(html_text):
        return {
            "status": "challenge",
            "items": [],
            "total_available": None,
            "has_next_page": False,
            "parser_warnings": [],
        }

    p = _SearchHtmlParser()
    p.feed(html_text)
    p.close()

    banner_low = clean_text(p.empty_banner_text, max_chars=400).lower()
    if not p.items and any(marker in banner_low for marker in _EMPTY_SEARCH_MARKERS):
        return {
            "status": "empty",
            "items": [],
            "total_available": 0,
            "has_next_page": False,
            "parser_warnings": [],
        }

    if not p.items:
        raise ValueError("search HTML contained zero catalog rows and no empty-search banner")

    items: list[dict[str, Any]] = []
    parser_warnings: list[str] = []
    for raw in p.items:
        href = raw["href"]
        pid = extract_product_id(f"{SITE_BASE}{href}" if href.startswith("/") else href) or ""
        title = clean_text(raw["title"], max_chars=400)
        cat_path = [clean_text(seg, max_chars=100) for seg in raw["path_parts"] if clean_text(seg, max_chars=100)]
        price_rub, price_native, currency, old_price_rub, discount_percent, p_warns = parse_price_display(
            raw["price_raw"],
            raw_old_price_text=raw["old_price_raw"],
            in_stock=True,
        )
        parser_warnings.extend(p_warns)
        sales_count, sales_label = parse_sales_indicator(raw["sales_raw"])
        items.append(
            {
                "product_id": pid,
                "title": title,
                "price_rub": price_rub,
                "price_native": price_native,
                "currency": currency,
                "old_price_rub": old_price_rub,
                "discount_percent": discount_percent,
                "delivery_type": classify_delivery_type(title, category_path=cat_path),
                "region": extract_region(title),
                "in_stock": True,
                "sales_count": sales_count,
                "sales_label": sales_label,
                "seller_name": clean_text(raw["seller_name"], max_chars=120),
                "category_path": cat_path,
                "url": page_link(href, SITE_BASE, PAGE_HOSTS),
                "image": image_url(raw["image"]),
            }
        )

    if items and all(not (it["product_id"] or it["title"]) for it in items):
        raise ValueError("parsed WMCentre search rows carry neither product_id nor title")

    total_available: int | None = None
    m_total = _TOTAL_HEADER_RE.search(p.total_header_text)
    if m_total:
        total_available = R.coerce_int(m_total.group(1))

    max_pager_page = page
    for href in p.pager_hrefs:
        m_page = _PAGER_PAGE_RE.search(href)
        if m_page:
            num = R.coerce_int(m_page.group(1))
            if num is not None and num > max_pager_page:
                max_pager_page = num
    has_next_page = max_pager_page > page

    return {
        "status": "ok",
        "items": items,
        "total_available": total_available,
        "has_next_page": has_next_page,
        "parser_warnings": parser_warnings,
    }


def _parse_signed_counter(raw: str) -> int | None:
    cleaned = re.sub(r"^[+-]\s*", "", clean_text(raw, max_chars=40)).strip()
    if not cleaned:
        return None
    val = R.coerce_int(cleaned)
    return val if val is not None and val >= 0 else None


# START_CONTRACT: parse_card_html
# PURPOSE: Parse WMCentre <article class='node'> card HTML and strictly verify requested product identity.
# INPUTS: Raw HTML string and validated numeric requested_id.
# OUTPUTS: Dict with status ('ok'|'challenge'), normalized card fields, and parser_warnings.
# SIDE_EFFECTS: Raises ValueError on missing article/title or product_id mismatch.
# END_CONTRACT: parse_card_html
def parse_card_html(html_text: str, *, requested_id: str) -> dict[str, Any]:
    """Parse WMCentre ``/item/<slug>-<id>`` SSR HTML."""
    if not isinstance(html_text, str) or not html_text.strip():
        raise ValueError("card HTML is empty")
    if looks_like_challenge(html_text):
        return {"status": "challenge", "parser_warnings": []}

    p = _CardHtmlParser()
    p.feed(html_text)
    p.close()

    if not p.found_article:
        raise ValueError("card HTML is missing required <article class='node'> product container")

    product_id = ""
    for candidate in (p.sku, p.form_id):
        if _BARE_ID_RE.fullmatch(candidate):
            product_id = candidate
            break
    if not product_id and p.canonical_href:
        product_id = (
            extract_product_id(
                f"{SITE_BASE}{p.canonical_href}" if p.canonical_href.startswith("/") else p.canonical_href
            )
            or ""
        )
    if not product_id:
        raise ValueError("card HTML carries no valid numeric product id")
    if product_id != requested_id:
        raise ValueError(f"card id mismatch: requested {requested_id}, got {product_id}")

    title = clean_text(p.title, max_chars=400)
    if not title:
        raise ValueError(f"card HTML for id={requested_id} carries no product title")

    avail_low = p.availability_href.lower()
    oos_text_low = clean_text(p.oos_banner_text, max_chars=300).lower()
    in_stock: bool | None
    if "outofstock" in avail_low or "discontinued" in avail_low or any(m in oos_text_low for m in _OOS_CARD_MARKERS):
        in_stock = False
    elif "instock" in avail_low:
        in_stock = True
    else:
        in_stock = None

    price_source = p.visible_price or (f"{p.meta_price} {p.meta_currency}".strip() if in_stock is not False else "")
    price_rub, price_native, currency, old_price_rub, discount_percent, price_warnings = parse_price_display(
        price_source,
        raw_old_price_text=p.visible_old_price,
        explicit_currency=p.meta_currency or None,
        in_stock=in_stock,
    )

    sales_count, sales_label = parse_sales_indicator(p.stats.get("продаж", ""))
    refunds_count = R.coerce_int(p.stats.get("возвратов"))
    if refunds_count is not None and refunds_count < 0:
        refunds_count = None
    review_count = R.coerce_int(p.stats.get("отзывов"))
    if review_count is not None and review_count < 0:
        review_count = None

    good_feedback = _parse_signed_counter(p.good_feedback_raw)
    bad_feedback = _parse_signed_counter(p.bad_feedback_raw)
    description = clean_text(p.description, max_chars=_MAX_DESCRIPTION_CHARS)

    return {
        "status": "ok",
        "product_id": product_id,
        "title": title,
        "price_rub": price_rub,
        "price_native": price_native,
        "currency": currency,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "delivery_type": classify_delivery_type(title, description=description),
        "region": extract_region(title),
        "in_stock": in_stock,
        "sales_count": sales_count,
        "sales_label": sales_label,
        "refunds_count": refunds_count,
        "review_count": review_count,
        "good_feedback": good_feedback,
        "bad_feedback": bad_feedback,
        "seller_name": clean_text(p.seller_name, max_chars=120),
        "updated_at": clean_text(p.updated_at, max_chars=40),
        "description": description,
        "url": page_link(p.canonical_href, SITE_BASE, PAGE_HOSTS) or f"{SITE_BASE}/item/{product_id}",
        "image": image_url(p.image_href),
        "parser_warnings": price_warnings,
    }


# END_BLOCK_HTML_PARSERS
