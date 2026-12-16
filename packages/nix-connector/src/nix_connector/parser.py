"""Pure parser and request-signing helpers for NIX (nix.ru).

No network, no asyncio, no FastMCP — pure functions tested directly against
trimmed real captures (including cp1251 decoding) so upstream markup drift
surfaces offline.

Key upstream behaviours encoded here (verified live 2026-12-03):
  1. **Windows-1251 encoding:** NIX HTML product cards are served in
     ``windows-1251`` (``cp1251``), while ``FastSearch/goods`` returns UTF-8
     JSON whose request ``sign`` uses ``cp1251`` URL-encoding (matching
     ``urlencode_1251`` + ``md5`` in ``general.min.js``).
  2. **Three price tiers:**
     - Everyday retail price (``price_rub``): «ЦЕНА» / ``meta_price`` on cards;
       in FastSearch rows, the right ``cell-half-price`` column («до») when two
       prices appear, or the left column when only one price appears (verified
       live on cards 756942 and 1039904).
     - Conditional prepayment/branch «СУПЕРЦЕНА» (``superprice_rub``): left
       column («от») when strictly below «до», or ``.superprice`` on cards.
       Never promoted to ``price_rub``.
     - Corporate non-cash price (``corporate_price_rub``): «за б/н юрлицам»
       in ``.price_bn`` on cards.
  3. **Installment decoy exclusion:** cards render ``В кредит онлайн за
     1 031 руб/мес`` inside ``#online_credit`` right below the price; both
     scoped selection and ``coerce_price`` reject it.
"""
# START_MODULE_CONTRACT
# PURPOSE: Decode cp1251 HTML, validate NIX card inputs, sign FastSearch params, and parse search/card payloads.
# SCOPE: Pure functions only; strict host/shape validation, separate price tiers, bounded specs extraction.
# DEPENDS: stdlib enum,hashlib,html,re,typing,urllib.parse; mcp_core.kit, mcp_core.resilience.
# LINKS: M-NIX; M-NIX-PARSER; M-RESILIENCE; M-KIT; R-NIX-CONNECTOR.prices; R-NIX-CONNECTOR.isolation; R-NAV-HOSTS; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ParseStatus: Enumerate search/card parse outcomes including CARD_MISMATCH for conflicting product IDs.
# decode_nix_html: Decode raw NIX HTML bytes honouring windows-1251/cp1251 or declared charset.
# urlencode_1251: Replicate NIX general.min.js cp1251 percent-encoding for FastSearch request signing.
# fast_search_sign: Compute MD5 signature over PHPSESSID and sorted non-empty FastSearch parameters.
# parse_card_target: Host- and shape-validate a numeric good_id or nix.ru /autocatalog/ URL.
# extract_offers_url: Extract and strictly validate a #goods_offers live offers data-url from card HTML.
# _CardIdentity: Read primary product IDs only from canonical and main offer markup.
# looks_like_captcha: Detect bot-challenge walls without false-positiving on normal NIX HTML.
# parse_search_payload: Parse FastSearch/goods JSON + HTML rows into typed dicts and pagination metadata.
# parse_offers_fragment: Parse a live goods.php?view=offers HTML fragment into validated prices and stock.
# merge_live_offers: Overlay validated live offers fields onto a parsed static product card.
# parse_card: Parse cp1251 product card HTML into prices, stock, brand/sku, and bounded #PriceTable specs.
# END_MODULE_MAP

from __future__ import annotations

import hashlib
import html as html_lib
import math
import re
import urllib.parse
from enum import StrEnum
from html.parser import HTMLParser
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

SITE_BASE = "https://www.nix.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("www.nix.ru", "nix.ru")
IMAGE_HOSTS: tuple[str, ...] = ("static.nix.ru", "www.nix.ru", "nix.ru")

_GOOD_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_AUTOCATALOG_PATH_RE = re.compile(r"^/autocatalog/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_.-]+_([1-9]\d{0,11})\.html)$")
_CHARSET_RE = re.compile(rb"charset\s*=\s*['\"]?([a-zA-Z0-9_-]+)", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_DIV_TAG_RE = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
_SUPERPRICE_CLASS = r"""\sclass\s*=\s*["'](?:[^"']*\s)?superprice(?:\s[^"']*)?["']"""
_OFFER_TAG_RE = re.compile(r"<(/?)(span|div)\b[^>]*>", re.IGNORECASE)
_MONTHLY_UNIT_RE = re.compile(r"^(?:₽|р\.|руб(?:ль|ля|лей)?\.?)?\s*(?:/|\b(?:в|за)\s+)\s*мес(?:яц)?\b", re.IGNORECASE)
_UNIT_TOKEN_RE = re.compile(r"<!--[\s\S]*?-->|<[^>]*>")
_INLINE_UNIT_TAG_RE = re.compile(r"<(/?)(span|b|strong|i|em|small|a)\b[^>]*>", re.IGNORECASE)
_UNIT_BOUNDARY_RE = re.compile(
    r"""\s(?:hidden(?=[\s=>])|aria-hidden\s*=\s*["']?true\b|data-(?:good|offer)[_-]?id\s*=)"""
    r"""|\sstyle\s*=\s*["'][^"']*\b(?:display\s*:\s*none|visibility\s*:\s*hidden)\b""",
    re.IGNORECASE,
)
_DECOY_DIV_RE = re.compile(
    r"""<div\b[^>]*(?:\sid\s*=\s*["']online_credit["']"""
    r"""|\sclass\s*=\s*["'](?:[^"']*\s)?pc-component-used(?:\s[^"']*)?["'])[^>]*>""",
    re.IGNORECASE,
)
_SUPPLY_DATE_RE = re.compile(r"^\d{2}\.\d{2}$")

_CAPTCHA_MARKERS: tuple[str, ...] = (
    "cf-browser-verification",
    "challenge-platform",
    "__cf_chl_opt",
    "qrator",
    "ddos-guard",
    "smartcaptcha",
    "just a moment...",
    "проверка браузера",
    "вы не робот",
)


class ParseStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    NO_PRODUCTS_FOUND = "no_products_found"
    EMPTY_CARD = "empty_card"
    CARD_MISMATCH = "card_mismatch"
    CAPTCHA = "captcha"


# START_BLOCK_ENCODING_AND_SIGNING


def decode_nix_html(raw: bytes, declared_encoding: str | None = None) -> str:
    """Decode raw NIX HTML bytes, defaulting to ``cp1251`` when charset is absent or latin-1."""
    enc = (declared_encoding or "").strip().lower()
    if not enc or enc in {"iso-8859-1", "latin-1", "latin1", "ascii"}:
        m = _CHARSET_RE.search(raw[:4096])
        if m:
            enc = m.group(1).decode("ascii", errors="ignore").lower()
    if not enc or enc in {"iso-8859-1", "latin-1", "latin1", "ascii"}:
        enc = "cp1251"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("cp1251", errors="replace")


def urlencode_1251(text: str) -> str:
    """Replicate NIX ``general.min.js`` ``urlencode_1251`` (cp1251 bytes, space -> ``+``)."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_.":
            out.append(ch)
        elif code == 32:
            out.append("+")
        else:
            try:
                encoded = ch.encode("cp1251")
            except UnicodeEncodeError:
                out.append("?")
            else:
                for byte in encoded:
                    out.append(f"%{byte:02X}")
    return "".join(out)


def fast_search_sign(anon_cookie: str, params: dict[str, Any]) -> str:
    """Compute NIX ``FastSearch/goods`` MD5 request checksum over anonymous storefront cookie + sorted params."""
    parts: list[str] = [anon_cookie]
    for key in sorted(params):
        if key in ("sign", "credentials"):
            continue
        val = params[key]
        if val is None or val == "" or val == [] or val == {}:
            continue
        parts.append(f"{key}-obj" if isinstance(val, (list, dict)) else str(val))
    src = urlencode_1251("|".join(parts))
    return hashlib.md5(src.encode("ascii"), usedforsecurity=False).hexdigest()


# END_BLOCK_ENCODING_AND_SIGNING
# START_BLOCK_URL_VALIDATION


def parse_card_target(good_id_or_url: str) -> tuple[str | None, str | None]:
    """Validate a NIX product identifier or URL, returning ``(good_id, canonical_url)``.

    Returns ``(good_id, None)`` for a bare numeric id or ``/goods.php?good_id=...``
    (which the server resolves via one strict same-host 301), ``(good_id, url)``
    for a full ``/autocatalog/<section>/<slug>_<id>.html`` URL on ``nix.ru``, or
    ``(None, None)`` for any malformed or off-host input.
    """
    raw = (good_id_or_url or "").strip()
    if not raw or "\\" in raw or ".." in raw:
        return None, None
    if _GOOD_ID_RE.fullmatch(raw):
        return raw, None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None, None
    if raw.startswith("/") and not raw.startswith("//"):
        path, query = parts.path, parts.query
    elif url_on_hosts(raw, ALLOWED_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + raw)
        path, query = parsed.path, parsed.query
    else:
        return None, None

    auto_m = _AUTOCATALOG_PATH_RE.fullmatch(path)
    if auto_m:
        section, filename, good_id = auto_m.group(1), auto_m.group(2), auto_m.group(3)
        return good_id, f"{SITE_BASE}/autocatalog/{section}/{filename}"

    if path == "/goods.php":
        qs = urllib.parse.parse_qs(query, keep_blank_values=False)
        gid = (qs.get("good_id") or [""])[0].strip()
        if _GOOD_ID_RE.fullmatch(gid):
            return gid, None
    return None, None


def is_valid_card_redirect(location: str) -> tuple[str | None, str | None]:
    """Verify a ``goods.php`` 301 target points strictly to a NIX ``/autocatalog/...`` card."""
    if not location:
        return None, None
    target = urllib.parse.urljoin(f"{SITE_BASE}/", location.strip())
    if not url_on_hosts(target, ALLOWED_HOSTS):
        return None, None
    return parse_card_target(target)


class _OffersUrlFinder(HTMLParser):
    """Locate the primary ``<div id="goods_offers" data-url="...">`` outside ignored containers."""

    def __init__(self) -> None:
        super().__init__()
        self.raw_url: str | None = None
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("template", "noscript"):
            self.ignored_depth += 1
        if self.ignored_depth or self.raw_url is not None:
            return
        if tag != "div":
            return
        data = dict(attrs)
        if data.get("id") == "goods_offers":
            val = (data.get("data-url") or "").strip()
            if val:
                self.raw_url = val

    def handle_endtag(self, tag: str) -> None:
        if self.ignored_depth and tag in ("template", "noscript"):
            self.ignored_depth -= 1


def extract_offers_url(html: str, *, expected_good_id: str = "") -> str | None:
    """Extract and strictly validate a NIX ``goods.php?view=offers`` URL from card HTML.

    Accepts only ``https`` on ``ALLOWED_HOSTS`` (no userinfo, no explicit port,
    no fragment), exact path ``/goods.php``, ``view=offers``, and a valid numeric
    ``good_id`` matching ``expected_good_id`` when provided.
    """
    if not html or "goods_offers" not in html:
        return None
    finder = _OffersUrlFinder()
    finder.feed(html)
    finder.close()
    raw = finder.raw_url or ""
    if not raw or "\\" in raw or ".." in raw or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or parts.username is not None
        or parts.password is not None
        or port is not None
        or host not in ALLOWED_HOSTS
        or not url_on_hosts(raw, ALLOWED_HOSTS)
        or parts.path != "/goods.php"
        or parts.fragment
    ):
        return None
    qs = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    if qs.get("view") != ["offers"]:
        return None
    gids = qs.get("good_id") or []
    if len(gids) != 1 or not _GOOD_ID_RE.fullmatch(gids[0]):
        return None
    if expected_good_id and gids[0] != expected_good_id:
        return None
    return f"https://{host}{parts.path}?{parts.query}"


class _CardIdentity(HTMLParser):
    """Collect NIX IDs from the page and primary offer, never replacement widgets or manufacturer SKUs."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.url = ""
        self.in_head = True
        self.offer_depth = 0
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("template", "noscript"):
            self.ignored_depth += 1
        if self.ignored_depth:
            return
        if tag == "body":
            self.in_head = False
        data = dict(attrs)
        element_id = data.get("id")
        if tag == "div" and (self.offer_depth or element_id == "goods_prices"):
            self.offer_depth += 1
        if self.offer_depth and element_id in ("goods_prices", "add_to_cart"):
            gid = (data.get("data-good_id") or "").strip()
            if _GOOD_ID_RE.fullmatch(gid):
                self.ids.add(gid)
        if tag != "link":
            return
        canonical = self.in_head and "canonical" in (data.get("rel") or "").lower().split()
        offer_url = self.offer_depth == 1 and "url" in (data.get("itemprop") or "").lower().split()
        if canonical or offer_url:
            href = (data.get("href") or "").strip()
            # A NIX HTTP or scheme-relative link can still identify the wrong
            # product. Only a safe page_link may appear in the tool response.
            target = f"https:{href}" if href.startswith("//") else href
            linked_id, _ = parse_card_target(target) if "/" in target else (None, None)
            if linked_id:
                self.ids.add(linked_id)
                safe_url = page_link(href, SITE_BASE, ALLOWED_HOSTS)
                if safe_url and (canonical or not self.url):
                    self.url = safe_url

    def handle_endtag(self, tag: str) -> None:
        if self.ignored_depth:
            if tag in ("template", "noscript"):
                self.ignored_depth -= 1
        elif tag == "head":
            self.in_head = False
        elif tag == "div" and self.offer_depth:
            self.offer_depth -= 1


# END_BLOCK_URL_VALIDATION
# START_BLOCK_HTML_HELPERS


def _clean_text(fragment: str) -> str:
    if not fragment:
        return ""
    text = html_lib.unescape(_HTML_TAG_RE.sub(" ", fragment))
    return _WS_RE.sub(" ", text).strip()


def _extract_balanced_div(html: str, start_idx: int) -> str | None:
    if start_idx < 0:
        return None
    depth = 0
    for match in _DIV_TAG_RE.finditer(html, start_idx):
        if match.group(1):
            depth -= 1
            if depth == 0:
                return html[start_idx : match.end()]
        else:
            depth += 1
    return None


def _meta_content(block: str, attr_name: str, attr_val: str) -> str:
    m = re.search(
        rf'<meta\b[^>]*\b{re.escape(attr_name)}=["\']{re.escape(attr_val)}["\'][^>]*\bcontent=["\']([^"\']*)["\']',
        block,
        re.IGNORECASE,
    ) or re.search(
        rf'<meta\b[^>]*\bcontent=["\']([^"\']*)["\'][^>]*\b{re.escape(attr_name)}=["\']{re.escape(attr_val)}["\']',
        block,
        re.IGNORECASE,
    )
    return html_lib.unescape(m.group(1)).strip() if m else ""


def _strip_price_prefix(text: str, prefixes: tuple[str, ...]) -> str:
    cleaned = text.strip()
    for prefix in prefixes:
        cleaned = re.sub(rf"^{prefix}\s*[:—–-]*\s*", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned


def looks_like_captcha(html: str) -> bool:
    if not html:
        return False
    low = html.lower()
    if "search-result-row" in low or 'id="goods_prices"' in low or "fs-result-alert" in low:
        return False
    return any(marker in low for marker in _CAPTCHA_MARKERS)


# END_BLOCK_HTML_HELPERS
# START_BLOCK_SEARCH_PARSER


def _parse_search_row(row: str) -> dict[str, Any] | None:
    """Parse one ``<tr class='search-result-row ...'>`` block from NIX FastSearch."""
    link_m = re.search(
        r"<a\b[^>]*class=['\"][^'\"]*\bt\b[^'\"]*['\"][^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>",
        row,
        re.S | re.IGNORECASE,
    ) or re.search(
        r"<a\b[^>]*href=['\"]([^'\"]+)['\"][^>]*class=['\"][^'\"]*\bt\b[^'\"]*['\"][^>]*>(.*?)</a>",
        row,
        re.S | re.IGNORECASE,
    )
    href = html_lib.unescape(link_m.group(1)).strip() if link_m else ""
    title = _clean_text(link_m.group(2)) if link_m else ""

    good_id = ""
    gid_m = re.search(r"_(\d{1,12})\.html$", href)
    if gid_m:
        good_id = gid_m.group(1)
    else:
        cb_m = re.search(r'class=[\'"][^\'"]*cmp-checkbox[^\'"]*[\'"][^>]*value=[\'"](\d+)[\'"]', row) or re.search(
            r'value=[\'"](\d+)[\'"][^>]*class=[\'"][^\'"]*cmp-checkbox', row
        )
        if cb_m:
            good_id = cb_m.group(1)

    url = page_link(href, SITE_BASE, ALLOWED_HOSTS)

    # Extract the two ``cell-half-price`` cells (NIX omits closing </td> tags).
    price_cells = re.findall(
        r"<td\b[^>]*class=['\"][^'\"]*\bcell-half-price\b[^'\"]*['\"][^>]*>(.*?)(?=<td\b|<tr\b|</tbody|</table|$)",
        row,
        re.S | re.IGNORECASE,
    )
    cleaned_cells = [_clean_text(cell) for cell in price_cells]
    c_left = cleaned_cells[0] if len(cleaned_cells) >= 1 else ""
    c_right = cleaned_cells[1] if len(cleaned_cells) >= 2 else ""

    price_rub: float | None = None
    superprice_rub: float | None = None
    price_refused = ""
    superprice_refused = ""

    if c_left and c_right:
        # Two columns populated: right ('до') is everyday retail ЦЕНА; left ('от') is conditional СУПЕРЦЕНА.
        p_left = R.coerce_price(c_left)
        p_right = R.coerce_price(c_right)
        price_rub = p_right
        if p_right is None:
            price_refused = c_right
        if p_left is None:
            superprice_refused = c_left
        elif p_right is not None and p_left < p_right:
            superprice_rub = p_left
    elif c_left:
        # Single column populated (verified on card 1039904): left IS everyday retail price, no superprice.
        price_rub = R.coerce_price(c_left)
        if price_rub is None:
            price_refused = c_left
    elif c_right:
        price_rub = R.coerce_price(c_right)
        if price_rub is None:
            price_refused = c_right

    avail_m = re.search(r'id=["\']sup_\d+["\'][^>]*>(.*?)</span>', row, re.S | re.IGNORECASE)
    availability = _clean_text(avail_m.group(1)) if avail_m else ""
    can_sell = "CanBeSold" in row

    avail_up = availability.upper()
    in_stock: bool | None
    in_stock_now: bool | None
    if avail_up == "ЕСТЬ":
        in_stock = True
        in_stock_now = True
    elif can_sell:
        in_stock = True
        in_stock_now = False if _SUPPLY_DATE_RE.fullmatch(availability) else None
    elif availability and any(tok in availability.lower() for tok in ("нет", "снят", "отсутств")):
        in_stock = False
        in_stock_now = False
    else:
        in_stock = None
        in_stock_now = None

    if not (title or good_id):
        return None

    return {
        "good_id": good_id,
        "title": title,
        "price_rub": price_rub,
        "superprice_rub": superprice_rub,
        "in_stock": in_stock,
        "in_stock_now": in_stock_now,
        "availability": availability,
        "url": url,
        "price_text": price_refused,
        "superprice_text": superprice_refused,
    }


# START_CONTRACT: parse_search_payload
# PURPOSE: Parse a NIX FastSearch/goods JSON envelope and its embedded HTML table into typed items.
# INPUTS: Parsed JSON object from FastSearch/goods and 1-based requested page number.
# OUTPUTS: Dict with status, items, total, page, page_count, has_next_page.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_search_payload
def parse_search_payload(payload: Any, *, page: int = 1) -> dict[str, Any]:
    """Parse ``POST /scripts/action.php/FastSearch/goods`` JSON response."""
    if not isinstance(payload, dict) or not isinstance(payload.get("goods"), dict):
        return {
            "status": ParseStatus.NO_PRODUCTS_FOUND,
            "items": [],
            "total": None,
            "page": page,
            "page_count": None,
            "has_next_page": False,
        }

    goods = payload["goods"]
    html = str(goods.get("html") or "")
    pages_html = str(goods.get("pages") or "")
    total = R.coerce_int(goods.get("total"))

    if looks_like_captcha(html):
        return {
            "status": ParseStatus.CAPTCHA,
            "items": [],
            "total": None,
            "page": page,
            "page_count": None,
            "has_next_page": False,
        }

    if total == 0 or "ничего не найдено" in html.lower():
        return {
            "status": ParseStatus.EMPTY,
            "items": [],
            "total": 0,
            "page": page,
            "page_count": 0,
            "has_next_page": False,
        }

    page_nums = [int(n) for n in re.findall(r"data-page=['\"](\d+)['\"]", pages_html)]
    page_count: int | None = max(page_nums) if page_nums else None
    if page_count is None and total is not None and total > 0:
        page_count = max(1, math.ceil(total / 100))

    raw_rows = re.split(r"<tr\s+class=['\"]search-result-row[^'\"]*['\"][^>]*>", html, flags=re.IGNORECASE)[1:]
    items: list[dict[str, Any]] = []
    for raw_row in raw_rows:
        parsed = _parse_search_row(raw_row)
        if parsed is not None:
            items.append(parsed)

    if not items:
        if (page_count is not None and page > page_count) or (
            total is not None and total > 0 and (page - 1) * 100 >= total
        ):
            return {
                "status": ParseStatus.EMPTY,
                "items": [],
                "total": total,
                "page": page,
                "page_count": page_count,
                "has_next_page": False,
            }
        return {
            "status": ParseStatus.NO_PRODUCTS_FOUND,
            "items": [],
            "total": total,
            "page": page,
            "page_count": page_count,
            "has_next_page": False,
        }

    resolved_pages = page_count or 1
    has_next = ("fs-page-next" in pages_html) or (page < resolved_pages)

    return {
        "status": ParseStatus.OK,
        "items": items,
        "total": total if total is not None else len(items),
        "page": page,
        "page_count": resolved_pages,
        "has_next_page": has_next,
    }


# END_BLOCK_SEARCH_PARSER
# START_BLOCK_CARD_PARSER


def _parse_specs_table(html: str, *, max_specs: int = 30) -> dict[str, str]:
    """Extract clean key-value hardware specs from NIX ``<table id="PriceTable">``."""
    pt_m = re.search(r'<table\b[^>]*\bid=["\']PriceTable["\'][^>]*>(.*?)</table>', html, re.S | re.IGNORECASE)
    if not pt_m:
        return {}
    body = pt_m.group(1)
    specs: dict[str, str] = {}
    for row in re.split(r"<tr\b[^>]*>", body, flags=re.IGNORECASE)[1:]:
        # Skip section headings (<td class="e" colspan='2'>)
        if re.search(r'<td\b[^>]*\bcolspan=["\']?2["\']?', row, re.IGNORECASE):
            continue
        cells = re.findall(r"<td\b[^>]*>(.*?)(?=<td\b|<tr\b|</tbody|</table|$)", row, re.S | re.IGNORECASE)
        if len(cells) < 2:
            continue
        key = _clean_text(cells[0])
        # Strip interactive helper links ('найти похожий...', 'совместимые...') from spec values
        val_raw = re.sub(r"<a\b[^>]*>(?:найти\s+похож|совместим|сравнить)[^<]*</a>", "", cells[1], flags=re.I | re.S)
        val = _clean_text(val_raw)
        if key and val and key not in specs:
            specs[key] = val[:200]
            if len(specs) >= max_specs:
                break
    return specs


def _adjacent_price_unit(html: str) -> str:
    """Read a short inline prefix without crossing a block, media, or parent boundary."""
    stack: list[str] = []
    chunks: list[str] = []
    end = 0
    for tag in _UNIT_TOKEN_RE.finditer(html):
        chunks.append(html[end : tag.start()])
        end = tag.end()
        markup = tag.group()
        if markup.startswith("<!--"):
            continue
        inline = _INLINE_UNIT_TAG_RE.fullmatch(markup)
        if not inline or _UNIT_BOUNDARY_RE.search(markup):
            break
        name = inline.group(2).lower()
        if not inline.group(1):
            if re.search(_SUPERPRICE_CLASS, markup, re.IGNORECASE) and not re.match(r"\s*</span\s*>", html[end:], re.I):
                break
            stack.append(name)
        elif not stack or stack.pop() != name:
            break
    else:
        chunks.append(html[end:].split("<", 1)[0])
    return _clean_text(" ".join(chunks))


def _card_superprice_text(html: str) -> str:
    """Stop at the matching span, not at the last span of the offer div."""
    if "superprice" not in html.lower():
        return ""
    # Superprices sit outside #goods_prices. Do not search the credit calculator
    # or the already-added button, even if they reuse the same CSS class.
    parts: list[str] = []
    pos = 0
    for decoy in _DECOY_DIV_RE.finditer(html):
        if decoy.start() < pos:
            continue
        parts.append(html[pos : decoy.start()])
        block = _extract_balanced_div(html, decoy.start())
        if not block:
            return "unclosed price decoy"
        pos = decoy.start() + len(block)
    if parts:
        parts.append(html[pos:])
        html = "".join(parts)

    cursor = 0
    while cursor < len(html):
        opening = re.search(rf"<span\b[^>]*{_SUPERPRICE_CLASS}[^>]*>", html[cursor:], re.IGNORECASE) or re.search(
            # Older non-span wrappers put the labelled amount in a child span.
            rf"{_SUPERPRICE_CLASS}[^>]*>СУПЕРЦЕНА[^0-9<]*<span\b[^>]*>",
            html[cursor:],
            re.IGNORECASE,
        )
        if not opening:
            return ""
        # The amount may be nested in .nowrap. Siblings can contain delivery
        # dates and times, but two amounts *inside* the offer remain ambiguous.
        depth = 1
        start = cursor + opening.end()
        raw: str | None = None
        next_cursor = len(html)
        for tag in _OFFER_TAG_RE.finditer(html, start):
            if tag.group(2).lower() == "div":
                next_cursor = tag.end()
                break
            if not depth:
                if not tag.group(1) and re.search(_SUPERPRICE_CLASS, tag.group(), re.IGNORECASE):
                    depth = 1
                    start = tag.end()
                continue
            depth += -1 if tag.group(1) else 1
            if depth == 0:
                value = _strip_price_prefix(_clean_text(html[start : tag.start()]), ("СУПЕРЦЕНА",))
                if not value:
                    continue
                # An adjacent unit can still qualify the amount as a monthly payment.
                unit = _adjacent_price_unit(html[tag.end() : tag.end() + 256])
                if _MONTHLY_UNIT_RE.match(unit):
                    return "monthly installment, not a superprice"
                if raw is not None and R.coerce_price(raw) != R.coerce_price(value):
                    return "conflicting superprice spans"
                raw = value
        if depth:
            return "unclosed superprice span"
        if raw:
            return raw
        if next_cursor <= cursor:
            return ""
        cursor = next_cursor
    return ""


_SUPPLY_CLASS_RE = re.compile(r"\bgoods-supply-type-(cheap|fast)\b", re.IGNORECASE)
_DIV_OPEN_RE = re.compile(r"<div\b([^>]*)>", re.IGNORECASE)
_CLASS_ATTR_RE = re.compile(r"""\bclass\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_INPUT_TAG_RE = re.compile(r"<input\b([^>]*)>", re.IGNORECASE)
_VALUE_ATTR_RE = re.compile(r"""\bvalue\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_CHECKED_ATTR_RE = re.compile(r"""\bchecked(?:\s*=\s*(?:["'][^"']*["']|\S+))?(?=\s|/|$)""", re.IGNORECASE)
_OFFER_MERGE_KEYS: tuple[str, ...] = (
    "price_rub",
    "superprice_rub",
    "corporate_price_rub",
    "in_stock",
    "availability",
    "price_text",
    "superprice_text",
    "corporate_price_text",
)


def _active_supply_type(html: str) -> str:
    """Detect the active NIX supply mode (``cheap`` or ``fast``) from checked radios or #goods_offers."""
    for inp in _INPUT_TAG_RE.finditer(html):
        attrs = inp.group(1)
        cls_m = _CLASS_ATTR_RE.search(attrs)
        if not cls_m or "type-of-supply-input" not in cls_m.group(1).lower().split():
            continue
        if not _CHECKED_ATTR_RE.search(attrs):
            continue
        val_m = _VALUE_ATTR_RE.search(attrs)
        if val_m:
            val = val_m.group(1).strip().lower()
            if val in {"cheap", "fast"}:
                return val
    wrap_m = re.search(r'<div\b[^>]*\bid=["\']goods_offers["\'][^>]*>', html, re.IGNORECASE)
    if wrap_m:
        cls_m = _CLASS_ATTR_RE.search(wrap_m.group(0))
        if cls_m:
            sup_m = _SUPPLY_CLASS_RE.search(cls_m.group(1))
            if sup_m:
                return sup_m.group(1).lower()
    return ""


def _find_price_div(
    prices_block: str,
    target_class: str,
    active_supply: str,
    *,
    exclude_class: str = "",
) -> str | None:
    """Select the active supply-mode price div inside ``#goods_prices``, falling back to the first match."""
    first_match: str | None = None
    supply_class = f"goods-supply-type-{active_supply}" if active_supply else ""
    for match in _DIV_OPEN_RE.finditer(prices_block):
        cls_m = _CLASS_ATTR_RE.search(match.group(1))
        if not cls_m:
            continue
        tokens = set(cls_m.group(1).lower().split())
        if target_class not in tokens or (exclude_class and exclude_class in tokens):
            continue
        block = _extract_balanced_div(prices_block, match.start())
        if block is None:
            continue
        body = block[len(match.group(0)) : -6] if block.lower().endswith("</div>") else block[len(match.group(0)) :]
        if supply_class and supply_class in tokens:
            return body
        if first_match is None:
            first_match = body
    return first_match


def _parse_offers_fields(html: str) -> dict[str, Any]:
    """Extract everyday, superprice, corporate prices and stock from a card or live offers fragment."""
    # Scope primary retail & corporate prices strictly inside #goods_prices (excludes #online_credit decoy).
    prices_attr = re.search(r'<div\b[^>]*\bid=["\']goods_prices["\'][^>]*>', html, re.IGNORECASE)
    prices_block = (_extract_balanced_div(html, prices_attr.start()) or "") if prices_attr else ""

    # Strip #online_credit subtree before reading prices as defense-in-depth against credit decoys.
    if prices_block:
        cred_m = re.search(r'<div\b[^>]*\bid=["\']online_credit["\'][^>]*>', prices_block, re.IGNORECASE)
        if cred_m:
            cred_blk = _extract_balanced_div(prices_block, cred_m.start())
            if cred_blk:
                prices_block = prices_block.replace(cred_blk, "")

    active_supply = _active_supply_type(prices_block) or _active_supply_type(html)
    cart_price_body = _find_price_div(prices_block, "price", active_supply, exclude_class="pc-component-used")
    meta_price = _meta_content(prices_block or html, "itemprop", "price")
    price_raw = (
        _strip_price_prefix(_clean_text(cart_price_body), ("ЦЕНА",)) if cart_price_body is not None else meta_price
    )
    price_rub = R.coerce_price(price_raw) if price_raw else None
    price_refused = price_raw if (price_raw and price_rub is None) else ""

    bn_body = _find_price_div(prices_block, "price_bn", active_supply)
    bn_raw = _strip_price_prefix(_clean_text(bn_body), ("за б/н юрлицам", "б/н")) if bn_body is not None else ""
    corporate_price_rub = R.coerce_price(bn_raw) if bn_raw else None
    bn_refused = bn_raw if (bn_raw and corporate_price_rub is None) else ""

    # Conditional branch/prepayment superprice (СУПЕРЦЕНА — 27 655 руб.)
    sp_raw = _card_superprice_text(html)
    sp_val = R.coerce_price(sp_raw) if sp_raw else None
    superprice_rub = sp_val if (sp_val is not None and (price_rub is None or sp_val < price_rub)) else None
    sp_refused = sp_raw if (sp_raw and sp_val is None) else ""

    avail_m = re.search(
        r'<link\b[^>]*\bitemprop=["\']availability["\'][^>]*\bhref=["\']([^"\']+)["\']', html, re.IGNORECASE
    )
    avail_uri = avail_m.group(1).strip() if avail_m else ""
    avail_tail = avail_uri.rsplit("/", 1)[-1] if avail_uri else ""
    in_stock: bool | None
    if avail_tail.lower() in {"instock", "limitedavailability", "onlineonly"}:
        in_stock = True
    elif avail_tail.lower() in {"outofstock", "soldout", "discontinued", "preorder"}:
        in_stock = False
    elif "CanBeSold" in prices_block:
        in_stock = True
    else:
        in_stock = None

    if in_stock is False:
        price_rub = None
        superprice_rub = None
        corporate_price_rub = None

    return {
        "price_rub": price_rub,
        "superprice_rub": superprice_rub,
        "corporate_price_rub": corporate_price_rub,
        "in_stock": in_stock,
        "availability": avail_tail or ("InStock" if in_stock is True else ("OutOfStock" if in_stock is False else "")),
        "price_text": price_refused,
        "superprice_text": sp_refused,
        "corporate_price_text": bn_refused,
    }


def parse_offers_fragment(html: str, *, expected_good_id: str = "") -> dict[str, Any]:
    """Parse a live ``goods.php?view=offers`` HTML fragment with identity checks."""
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA}
    low = html.lower()
    if (
        'id="goods_prices"' not in low
        and "id='goods_prices'" not in low
        and 'itemprop="price"' not in low
        and 'itemprop="availability"' not in low
    ):
        return {"status": ParseStatus.EMPTY_CARD}

    identity = _CardIdentity()
    identity.feed(html)
    identity.close()
    if expected_good_id:
        identity.ids.add(expected_good_id)
    if len(identity.ids) > 1:
        return {"status": ParseStatus.CARD_MISMATCH}

    fields = _parse_offers_fields(html)
    return {
        "status": ParseStatus.OK,
        "good_id": next(iter(identity.ids), expected_good_id),
        **fields,
    }


def merge_live_offers(card: dict[str, Any], offers: dict[str, Any]) -> dict[str, Any]:
    """Overlay validated live offers prices/stock onto a static card while preserving static metadata."""
    merged = dict(card)
    for key in _OFFER_MERGE_KEYS:
        if key in offers:
            merged[key] = offers[key]
    if not merged.get("availability") and merged.get("in_stock") is None and card.get("availability"):
        merged["availability"] = card["availability"]
    return merged


# START_CONTRACT: parse_card
# PURPOSE: Parse a decoded NIX product card HTML page into separate price tiers, stock, and specs.
# INPUTS: Decoded card HTML string, optional good_id and canonical url.
# OUTPUTS: Dict with status and typed card fields; conflicting product IDs yield CARD_MISMATCH without prices.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_card
def parse_card(html: str, *, good_id: str = "", url: str = "") -> dict[str, Any]:
    """Parse a decoded NIX ``/autocatalog/..._<id>.html`` page."""
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA}

    has_product_marker = (
        'itemtype="http://schema.org/Product"' in html
        or 'itemtype="https://schema.org/Product"' in html
        or 'id="goods_prices"' in html
    )
    if not has_product_marker:
        return {"status": ParseStatus.EMPTY_CARD}

    h1_m = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.S | re.IGNORECASE)
    title = _clean_text(h1_m.group(1)) if h1_m else ""
    if not title:
        return {"status": ParseStatus.EMPTY_CARD}

    brand = _meta_content(html, "itemprop", "brand")
    sku = _meta_content(html, "itemprop", "sku")

    desc_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bgoods_description\b[^"\']*["\'][^>]*>(.*?)</div>', html, re.S)
    spec_summary = ""
    if desc_m:
        raw_desc = html_lib.unescape(_HTML_TAG_RE.sub(" ", desc_m.group(1)))
        parts = [p.strip(" ,;") for p in raw_desc.split("✔") if p.strip(" ,;")]
        spec_summary = _WS_RE.sub(" ", "; ".join(parts) if parts else raw_desc).strip()

    offer_fields = _parse_offers_fields(html)

    identity = _CardIdentity()
    identity.feed(html)
    identity.close()
    url_id, _ = parse_card_target(url)
    identity.ids.update(gid for gid in (good_id, url_id) if gid)
    if len(identity.ids) > 1:
        return {"status": ParseStatus.CARD_MISMATCH}
    resolved_gid = next(iter(identity.ids), "")
    resolved_url = identity.url or page_link(url, SITE_BASE, ALLOWED_HOSTS)

    og_img = _meta_content(html, "property", "og:image")
    image = page_link(og_img, SITE_BASE, IMAGE_HOSTS)

    specs = _parse_specs_table(html)

    return {
        "status": ParseStatus.OK,
        "good_id": resolved_gid,
        "title": title,
        "brand": brand,
        "sku": sku,
        "spec_summary": spec_summary,
        "specs": specs,
        "url": resolved_url,
        "image": image,
        **offer_fields,
    }


# END_BLOCK_CARD_PARSER
