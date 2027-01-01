"""Pure HTML parser and input validator for CompDay.ru pages.

Zero network, zero asyncio, zero FastMCP imports: every function in this module
is deterministic and tested offline against trimmed live HTML captures.

Price semantics verified live on 2026-12-03 (including ``/assets/js/page.ext.js``):
- Search pages (``/search/?q=...``) render all matching tiles inside
  ``<div id="catItems">`` (first 15 carry ``item active``, the rest carry
  ``item `` for client-side pagination). Each tile displays ONLY
  ``<b class="actual price">`` — which equals the card's cash-only discounted
  price, NOT the card/non-cash price.
- Product cards (``/<category>/<id>.htm``) render two distinct consumer prices
  inside ``#pageProductCard section aside``:
    * ``<b class="card price">`` («Цена:») — regular non-cash price (card,
      online, credit, cashless). Mapped to ``price_rub``.
    * ``<b class="actual cash price">`` («Цена со скидкой:») — cash-only
      discounted price. Mapped to ``price_cash_rub``.
    * Optional ``<i class="price old">`` — struck-through reference price.
      Mapped to ``price_old_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate CompDay card targets and parse CompDay SSR search and card HTML purely.
# SCOPE: Offline HTML parsing, strict host/path validation, cash vs card price extraction; no I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; stdlib dataclasses, html, html.parser, json, re, typing, urllib.parse.
# LINKS: M-COMPDAY; M-COMPDAY-PARSER; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NAV-HOSTS; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# COMPDAY_HOSTS: Allowed exact hosts for CompDay links and card inputs.
# SITE_BASE: Canonical HTTPS origin for CompDay.
# ParseStatus: Outcome codes distinguishing ok, empty results, challenge and drift.
# parse_card_target: Validate a bare product id, site-relative path or CompDay URL.
# looks_like_challenge: Detect real anti-bot/challenge pages without false positives.
# parse_search: Extract search metadata and all rendered tiles from /search/?q= HTML.
# parse_card: Bind consistent page IDs to the request before exposing card/cash prices, availability and specs.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

COMPDAY_HOSTS: tuple[str, ...] = ("www.compday.ru", "compday.ru")
SITE_BASE = "https://www.compday.ru"

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_BARE_ID_RE = re.compile(r"^[1-9]\d{0,11}$")
_CARD_PATH_RE = re.compile(r"^/([a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)/([1-9]\d{0,11})\.htm$")
_RESERVED_FIRST_SEGMENTS = frozenset(
    {"news", "my", "cart", "payment", "feedback", "search", "html", "files", "assets", "admin", "api"}
)
_QUERY_ECHO_RE = re.compile(r'Результаты поиска\s+"([^"]*)"', re.IGNORECASE)
_CODE_RE = re.compile(r"КОД ТОВАРА:\s*(\d{1,12})", re.IGNORECASE)
_OUT_OF_STOCK_RE = re.compile(r"(?:нет в наличии|отсутствует|снят с производства|недоступен)", re.IGNORECASE)
_CHALLENGE_MARKERS = (
    "cf-challenge",
    "challenge-platform",
    "__cf_chl_",
    "ddos-guard",
    "smartcaptcha",
    "qrator",
    "just a moment...",
    "checking your browser",
)


class ParseStatus:
    """Outcome codes produced by CompDay HTML parsers."""

    OK = "ok"
    EMPTY_RESULTS = "empty_results"
    CHALLENGE = "challenge"
    NO_CONTENT = "no_content"


# START_BLOCK_MINI_DOM
@dataclass
class _Node:
    """Minimal read-only HTML element node built via stdlib ``HTMLParser``."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node | str] = field(default_factory=list)

    @property
    def classes(self) -> frozenset[str]:
        raw = self.attrs.get("class", "")
        return frozenset(raw.split()) if raw else frozenset()

    def has_classes(self, *names: str) -> bool:
        cls = self.classes
        return all(name in cls for name in names)

    def text(self, *, skip_tags: frozenset[str] = frozenset({"script", "style"})) -> str:
        parts: list[str] = []
        self._collect_text(parts, skip_tags)
        return " ".join("".join(parts).split())

    def _collect_text(self, parts: list[str], skip_tags: frozenset[str]) -> None:
        if self.tag in skip_tags:
            return
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag == "br":
                parts.append(" ")
            else:
                child._collect_text(parts, skip_tags)

    def iter_elements(self) -> list[_Node]:
        out: list[_Node] = []
        stack: list[_Node] = [self]
        while stack:
            node = stack.pop()
            out.append(node)
            for child in reversed(node.children):
                if isinstance(child, _Node):
                    stack.append(child)
        return out

    def find_by_id(self, element_id: str) -> _Node | None:
        for node in self.iter_elements():
            if node.attrs.get("id") == element_id:
                return node
        return None

    def find_first(self, tag: str | None = None, *, classes: tuple[str, ...] = ()) -> _Node | None:
        for node in self.iter_elements():
            if tag is not None and node.tag != tag:
                continue
            if classes and not node.has_classes(*classes):
                continue
            return node
        return None

    def find_all(self, tag: str | None = None, *, classes: tuple[str, ...] = ()) -> list[_Node]:
        out: list[_Node] = []
        for node in self.iter_elements():
            if tag is not None and node.tag != tag:
                continue
            if classes and not node.has_classes(*classes):
                continue
            out.append(node)
        return out


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="#document")
        self._stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        node = _Node(tag=lower, attrs={k.lower(): (v or "") for k, v in attrs})
        self._stack[-1].children.append(node)
        if lower not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        node = _Node(tag=lower, attrs={k.lower(): (v or "") for k, v in attrs})
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == lower:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)


def _parse_tree(html: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


# END_BLOCK_MINI_DOM


# START_BLOCK_INPUT_VALIDATION
# START_CONTRACT: parse_card_target
# PURPOSE: Validate a CompDay product id, site-relative path or URL before any HTTP call.
# INPUTS: Raw string argument from compday_card.
# OUTPUTS: (product_id, canonical_path_or_None) where canonical_path is None for a bare numeric id.
# SIDE_EFFECTS: None; raises ValueError on foreign hosts, bad schemes or non-product paths.
# END_CONTRACT: parse_card_target
def parse_card_target(product_id_or_url: str) -> tuple[str, str | None]:
    """Validate and normalize a CompDay product id, path, or URL (R-NAV-HOSTS).

    Accepts:
    - Bare numeric product id (e.g. ``"482304"``) -> ``("482304", None)``
    - Site-relative product path (e.g. ``"/komplektuyuszie/protsessory/482304.htm"``)
    - Full HTTPS/HTTP or schemeless URL on ``www.compday.ru`` / ``compday.ru``

    Rejects foreign hosts, userinfo/backslash tricks, non-HTTP schemes, path
    traversal and reserved non-product sections (``/my/``, ``/cart/``, ``/news/``).
    """
    raw = (product_id_or_url or "").strip()
    if not raw:
        raise ValueError("product_id_or_url must not be empty")
    if _BARE_ID_RE.fullmatch(raw):
        return raw, None

    if raw.startswith("/") and not raw.startswith("//") and "\\" not in raw:
        path = urllib.parse.urlsplit(raw).path
    elif url_on_hosts(raw, COMPDAY_HOSTS, allow_schemeless=True):
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.scheme:
            parsed = urllib.parse.urlsplit("https://" + raw)
        path = parsed.path
    else:
        raise ValueError(
            "invalid CompDay product_id_or_url: expected a numeric product id or a URL on compday.ru / www.compday.ru"
        )

    match = _CARD_PATH_RE.fullmatch(path)
    if not match:
        raise ValueError(
            "invalid CompDay product path: expected '/<category>/<digits>.htm' (e.g. '/komplektuyuszie/protsessory/482304.htm')"
        )
    category_path, product_id = match.group(1), match.group(2)
    segments = category_path.split("/")
    if any(seg in {".", ".."} for seg in segments) or segments[0].lower() in _RESERVED_FIRST_SEGMENTS:
        raise ValueError(f"path {path!r} is not a CompDay product catalog route")
    return product_id, path


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_SEARCH_PARSER
def looks_like_challenge(html: str) -> bool:
    """True when HTML matches a known bot-wall or interstitial challenge."""
    head = html[:24_000].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


def _category_from_path(path: str) -> str:
    match = _CARD_PATH_RE.fullmatch(path)
    return match.group(1) if match else ""


def _parse_search_tile(tile: _Node) -> dict[str, Any] | None:
    tile_id = tile.attrs.get("id", "")
    pid = tile_id.removeprefix("catItem") if tile_id.startswith("catItem") else ""
    name_el = tile.find_first("a", classes=("name",))
    if name_el is None:
        return None
    href = name_el.attrs.get("href", "").strip()
    title = name_el.text()
    url = page_link(href, SITE_BASE, COMPDAY_HOSTS)
    path = urllib.parse.urlsplit(url).path if url else ""
    category_path = _category_from_path(path)
    if category_path.split("/", 1)[0].lower() in _RESERVED_FIRST_SEGMENTS:
        return None
    path_match = _CARD_PATH_RE.fullmatch(path)
    if not _BARE_ID_RE.fullmatch(pid):
        pid = path_match.group(2) if path_match else ""
    elif path_match and pid != path_match.group(2):
        return None
    if not pid or not title:
        return None

    img_el = tile.find_first("img")
    image = page_link(img_el.attrs.get("src", ""), SITE_BASE, COMPDAY_HOSTS) if img_el is not None else ""
    desc_el = tile.find_first("span", classes=("description",))
    description = desc_el.text() if desc_el is not None else ""

    price_el = tile.find_first("b", classes=("actual", "price"))
    raw_price = price_el.text() if price_el is not None else ""
    price_cash_rub = R.coerce_price(raw_price) if raw_price else None
    refused_cash_text = raw_price if raw_price and price_cash_rub is None else ""

    has_buy = tile.find_first("a", classes=("add2cart",)) is not None
    return {
        "product_id": pid,
        "title": title,
        "description": description,
        "category_path": category_path,
        "price_rub": None,
        "price_cash_rub": price_cash_rub,
        "price_kind": "cash" if price_cash_rub is not None else None,
        "price_cash_raw": refused_cash_text,
        "in_stock": True if has_buy else None,
        "url": url,
        "image": image,
    }


# START_CONTRACT: parse_search
# PURPOSE: Parse CompDay /search/?q=... SSR HTML into structured search metadata and item dicts.
# INPUTS: Raw HTML text from compday.ru.
# OUTPUTS: Dict with status, query, total_available and items list.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_search
def parse_search(html: str) -> dict[str, Any]:
    """Parse CompDay's server-rendered search page."""
    if looks_like_challenge(html):
        return {"status": ParseStatus.CHALLENGE, "query": "", "total_available": None, "items": []}

    tree = _parse_tree(html)
    page_cat = tree.find_by_id("pageCategory")
    if page_cat is None:
        return {"status": ParseStatus.NO_CONTENT, "query": "", "total_available": None, "items": []}

    h1 = page_cat.find_first("h1")
    h1_text = h1.text() if h1 is not None else ""
    echo_match = _QUERY_ECHO_RE.search(h1_text)
    query = echo_match.group(1) if echo_match else ""
    total_attr = h1.attrs.get("data-total", "") if h1 is not None else ""
    total_available = R.coerce_int(total_attr) if total_attr else None

    cat_items = page_cat.find_by_id("catItems")
    if cat_items is None:
        if h1 is not None and "результаты поиска" in h1_text.lower() and (total_available in (None, 0)):
            return {"status": ParseStatus.EMPTY_RESULTS, "query": query, "total_available": 0, "items": []}
        return {"status": ParseStatus.NO_CONTENT, "query": query, "total_available": total_available, "items": []}

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for child in cat_items.children:
        if not isinstance(child, _Node) or child.tag != "div" or not child.has_classes("item"):
            continue
        parsed = _parse_search_tile(child)
        if parsed is None or parsed["product_id"] in seen_ids:
            continue
        seen_ids.add(parsed["product_id"])
        items.append(parsed)

    if not items:
        if total_available == 0:
            return {"status": ParseStatus.EMPTY_RESULTS, "query": query, "total_available": 0, "items": []}
        return {"status": ParseStatus.NO_CONTENT, "query": query, "total_available": total_available, "items": []}

    return {
        "status": ParseStatus.OK,
        "query": query,
        "total_available": total_available if total_available is not None else len(items),
        "items": items,
    }


# END_BLOCK_SEARCH_PARSER


# START_BLOCK_CARD_PARSER
def _extract_ld_product(tree: _Node) -> dict[str, Any]:
    for script in tree.find_all("script"):
        if script.attrs.get("type", "").lower() != "application/ld+json":
            continue
        raw = "".join(c for c in script.children if isinstance(c, str)).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product":
            return data
    return {}


def _extract_availability(aside: _Node) -> tuple[str, bool | None]:
    availability_text = ""
    for p_node in aside.find_all("p"):
        text = p_node.text()
        if "товар доступен" in text.lower():
            strong = p_node.find_first("strong")
            if strong is not None and strong.text():
                availability_text = strong.text()
            elif ":" in text:
                availability_text = text.split(":", 1)[1].strip()
            break

    has_buy = aside.find_first(classes=("add2cart",)) is not None
    if availability_text and _OUT_OF_STOCK_RE.search(availability_text):
        return availability_text, False
    if availability_text or has_buy:
        return availability_text, True
    return "", None


def _extract_specs(article: _Node) -> dict[str, str]:
    specs: dict[str, str] = {}
    tab_specs = article.find_by_id("tab-specs")
    if tab_specs is None:
        return specs
    for row in tab_specs.find_all("tr"):
        cells = [c for c in row.children if isinstance(c, _Node) and c.tag == "td"]
        if len(cells) != 2 or cells[0].attrs.get("colspan"):
            continue
        key = cells[0].text()
        val = cells[1].text()
        if key and val and key not in specs:
            specs[key] = val
    return specs


def _card_id(article: _Node, heading: _Node | None, ld_url: str, requested_url: str) -> str | None:
    """The requested path can disprove, but never supply, the observed product id."""
    candidates = {article.attrs.get("data-id", "").strip()}
    code = article.find_by_id("catCode")
    if code is not None and (match := _CODE_RE.search(code.text())):
        candidates.add(match.group(1))
    if heading is not None:
        name_id = heading.attrs.get("id", "")
        if name_id.startswith("catName"):
            candidates.add(name_id.removeprefix("catName"))
    candidates.discard("")
    if len(candidates) != 1:
        return None
    pid = candidates.pop()
    if not _BARE_ID_RE.fullmatch(pid):
        return None
    for url in (ld_url, requested_url):
        if url and (path := _CARD_PATH_RE.fullmatch(urllib.parse.urlsplit(url).path)) and path.group(2) != pid:
            return None
    return pid


# START_CONTRACT: parse_card
# PURPOSE: Parse CompDay product card HTML into structured pricing, stock and specs.
# INPUTS: Raw HTML text and optional fallback canonical URL.
# OUTPUTS: Dict with status, product_id, title, card/cash/old prices, availability and specs.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_card
def parse_card(html: str, *, fallback_url: str = "") -> dict[str, Any]:
    """Parse CompDay's server-rendered product card page."""
    if looks_like_challenge(html):
        return {"status": ParseStatus.CHALLENGE}

    tree = _parse_tree(html)
    article = tree.find_by_id("pageProductCard")
    if article is None:
        return {"status": ParseStatus.NO_CONTENT}

    h1 = article.find_first("h1")
    title = ""
    if h1 is not None:
        title = (h1.attrs.get("data-name") or "").strip() or h1.text()

    desc_el = article.find_first("p", classes=("announce",))
    description = desc_el.text() if desc_el is not None else ""

    card_img = article.find_by_id("cardImg")
    image = ""
    if card_img is not None:
        img_el = card_img.find_first("img")
        raw_img = img_el.attrs.get("src", "") if img_el is not None else ""
        if raw_img and not raw_img.rstrip("/").endswith("/Array"):
            image = page_link(raw_img, SITE_BASE, COMPDAY_HOSTS)

    ld_product = _extract_ld_product(tree)
    ld_url = page_link(ld_product.get("url", ""), SITE_BASE, COMPDAY_HOSTS)
    product_id = _card_id(article, h1, ld_url, fallback_url)
    if product_id is None:
        return {"status": ParseStatus.NO_CONTENT}
    url = ld_url or page_link(fallback_url, SITE_BASE, COMPDAY_HOSTS)
    category_path = _category_from_path(urllib.parse.urlsplit(url).path) if url else ""

    first_section = article.find_first("section")
    aside = first_section.find_first("aside") if first_section is not None else None

    price_rub: float | None = None
    price_cash_rub: float | None = None
    price_old_rub: float | None = None
    price_raw = ""
    price_cash_raw = ""
    availability_text = ""
    in_stock: bool | None = None

    if aside is not None:
        card_b = aside.find_first("b", classes=("card", "price"))
        if card_b is not None:
            raw_card = card_b.text()
            price_rub = R.coerce_price(raw_card) if raw_card else None
            if raw_card and price_rub is None:
                price_raw = raw_card

        cash_b = aside.find_first("b", classes=("actual", "cash", "price"))
        if cash_b is not None:
            raw_cash = cash_b.text()
            price_cash_rub = R.coerce_price(raw_cash) if raw_cash else None
            if raw_cash and price_cash_rub is None:
                price_cash_raw = raw_cash

        old_i = aside.find_first("i", classes=("price", "old"))
        if old_i is not None and old_i.text():
            price_old_rub = R.coerce_price(old_i.text())

        availability_text, in_stock = _extract_availability(aside)

    price_kind = "regular" if price_rub is not None else ("cash" if price_cash_rub is not None else None)
    specs = _extract_specs(article)

    return {
        "status": ParseStatus.OK,
        "product_id": product_id,
        "title": title,
        "description": description,
        "category_path": category_path,
        "price_rub": price_rub,
        "price_cash_rub": price_cash_rub,
        "price_old_rub": price_old_rub,
        "price_kind": price_kind,
        "price_raw": price_raw,
        "price_cash_raw": price_cash_raw,
        "in_stock": in_stock,
        "availability_text": availability_text,
        "specs": specs,
        "url": url,
        "image": image,
    }


# END_BLOCK_CARD_PARSER
