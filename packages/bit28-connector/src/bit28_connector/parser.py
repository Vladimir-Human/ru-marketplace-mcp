"""Pure HTML parser and input validator for 28BIT.ru pages.

Zero network, zero asyncio, zero FastMCP imports: every function in this module
is deterministic and tested offline against trimmed live HTML captures.

Key upstream behaviours verified live on 2026-12-03:
- Search (``https://28bit.ru/search/?query=<q>&page=<n>``) renders 32 tiles per
  page in ``.products__item`` containers, with total count in
  ``.filters-result__title`` («Найдено N товаров») and real multi-page links in
  ``.pagination``.
- Compare prices on tiles without a discount literally render ``0 ₽`` — coerced
  to ``None`` via ``mcp_core.resilience.coerce_price``.
- Bonus tooltips inside tiles and cards embed decoy currency amounts
  (``300 ₽``, ``1 ₽``), and cards include optional paid services (``+350 ₽``)
  and pickup discounts (``Выгода 100 ₽``). Prices are read strictly from
  ``.js-product-price`` / ``.js-product-compare-price`` inside the price block.
- Out-of-stock cards (``.stock.out-of-stock``) render an EMPTY visible buy-panel
  price container while keeping a stale last price in hidden
  ``schema.org/Offer`` alongside ``Discontinued``. The parser reads ONLY the
  visible buy panel so out-of-stock cards return ``price_rub=None``.
- Buyer reviews are server-rendered in ``schema.org/Review`` microdata with
  author names; author identities are NEVER extracted (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate 28BIT card targets and parse 28BIT Webasyst SSR search and card HTML purely.
# SCOPE: Offline HTML parsing, strict host/slug validation, decoy-safe pricing and author-free reviews; no I/O.
# DEPENDS: mcp_core.kit, mcp_core.resilience; stdlib dataclasses, html, html.parser, json, re, typing, urllib.parse.
# LINKS: M-BIT28; M-BIT28-PARSER; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# BIT28_HOSTS: Allowed exact hosts for 28BIT links and card inputs.
# SITE_BASE: Canonical HTTPS origin for 28BIT.
# ParseStatus: Outcome codes distinguishing ok, empty results, challenge and drift.
# parse_card_target: Validate a numeric id/SKU, product slug or 28BIT URL.
# looks_like_challenge: Detect real anti-bot/challenge pages without false positives.
# parse_search: Extract search totals, pagination and product tiles from /search/?query= HTML.
# parse_card: Extract buy-panel pricing, payment terms, stock, specs and reviews from /<slug>/.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

BIT28_HOSTS: tuple[str, ...] = ("28bit.ru", "www.28bit.ru")
SITE_BASE = "https://28bit.ru"

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_BARE_DIGITS_RE = re.compile(r"^[1-9]\d{0,11}$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,180}$")
_RESERVED_SLUGS = frozenset(
    {
        "search",
        "cart",
        "checkout",
        "category",
        "my",
        "login",
        "signup",
        "forgotpassword",
        "admin",
        "api",
        "wa-apps",
        "wa-data",
        "ajaxconfigurator",
        "konfigurator",
        "pcsets",
        "compare",
        "favorite",
        "order",
        "orders",
        "profile",
        "account",
    }
)
_QUERY_ECHO_RE = re.compile(r"Результаты по запросу\s*[«\"]([^»\"]*)[»\"]", re.IGNORECASE)
_TOTAL_RE = re.compile(r"Найдено\s+(\d[\d\s\u00a0]*)", re.IGNORECASE)
_BONUS_RE = re.compile(r"\+\s*(\d[\d\s\u00a0]*)")
_SKU_STOCK_RE = re.compile(r"^sku-(\d+)-stock$")
_ZERO_PRICE_RE = re.compile(r"^\s*0(?:[.,]0+)?\s*(?:₽|руб\.?)?\s*$", re.IGNORECASE)
_BENEFIT_PREFIX_RE = re.compile(r"^\s*выгода\s+", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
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
    """Outcome codes produced by 28BIT HTML parsers."""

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

    def text(
        self,
        *,
        skip_tags: frozenset[str] = frozenset({"script", "style", "template", "svg"}),
        skip_classes: frozenset[str] = frozenset(),
    ) -> str:
        parts: list[str] = []
        self._collect_text(parts, skip_tags, skip_classes)
        return " ".join("".join(parts).split())

    def _collect_text(self, parts: list[str], skip_tags: frozenset[str], skip_classes: frozenset[str]) -> None:
        if self.tag in skip_tags:
            return
        if skip_classes and (self.classes & skip_classes):
            return
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag == "br":
                parts.append(" ")
            else:
                child._collect_text(parts, skip_tags, skip_classes)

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
# PURPOSE: Validate a 28BIT product slug, numeric SKU/id or URL before any HTTP call.
# INPUTS: Raw string argument from bit28_card.
# OUTPUTS: (numeric_id_or_None, slug_or_None); exactly one element is non-None.
# SIDE_EFFECTS: None; raises ValueError on foreign hosts, bad schemes or reserved routes.
# END_CONTRACT: parse_card_target
def parse_card_target(product_id_or_url: str) -> tuple[str | None, str | None]:
    """Validate and normalize a 28BIT product target (R-NAV-HOSTS).

    Accepts:
    - Bare numeric product id or SKU (e.g. ``"27177"`` or ``"29128"``) -> ``(digits, None)``
    - Bare product slug (e.g. ``"protsessor-amd-ryzen-7-9700x-oem-100-000001404"``) -> ``(None, slug)``
    - Site-relative ``/<slug>/`` or URL on ``28bit.ru`` / ``www.28bit.ru`` -> ``(None, slug)``

    Rejects foreign hosts, userinfo/backslash tricks, non-HTTP schemes, multi-segment
    non-product routes and reserved account/cart/search slugs.
    """
    raw = (product_id_or_url or "").strip()
    if not raw:
        raise ValueError("product_id_or_url must not be empty")
    if raw.isdigit():
        if _BARE_DIGITS_RE.fullmatch(raw):
            return raw, None
        raise ValueError(f"invalid 28BIT numeric id/SKU {raw!r}: expected positive digits")
    if "/" not in raw and "\\" not in raw and ":" not in raw and "." not in raw:
        if _SLUG_RE.fullmatch(raw) and raw.lower() not in _RESERVED_SLUGS:
            return None, raw
        raise ValueError(f"invalid 28BIT product slug {raw!r}")

    if raw.startswith("/") and not raw.startswith("//") and "\\" not in raw:
        path = urllib.parse.urlsplit(raw).path
    elif url_on_hosts(raw, BIT28_HOSTS, allow_schemeless=True):
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.scheme:
            parsed = urllib.parse.urlsplit("https://" + raw)
        path = parsed.path
    else:
        raise ValueError(
            "invalid 28BIT product_id_or_url: expected a product slug, numeric SKU/id or a URL on 28bit.ru"
        )

    stripped = path.strip("/")
    if not stripped or "/" in stripped or not _SLUG_RE.fullmatch(stripped):
        raise ValueError(f"invalid 28BIT product path {path!r}: expected '/<product-slug>/'")
    if stripped.lower() in _RESERVED_SLUGS or stripped.isdigit():
        raise ValueError(f"path {path!r} is not a 28BIT product card route")
    return None, stripped


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_SEARCH_PARSER
def looks_like_challenge(html: str) -> bool:
    """True when HTML matches a known bot-wall or interstitial challenge."""
    head = html[:24_000].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


def _clean_image_url(raw: str) -> str:
    candidate = (raw or "").strip()
    if not candidate or candidate.startswith("data:") or "dummy.svg" in candidate:
        return ""
    return page_link(candidate, SITE_BASE, BIT28_HOSTS)


def _parse_compare_price(raw_text: str) -> float | None:
    """Parse a 28BIT compare price, treating upstream ``0 ₽`` sentinel as None."""
    if not raw_text or _ZERO_PRICE_RE.match(raw_text):
        return None
    return R.coerce_price(raw_text)


def _stock_from_node(stock_node: _Node | None) -> tuple[bool | None, str]:
    if stock_node is None:
        return None, ""
    label = stock_node.text()
    cls = stock_node.classes
    if "in-stock" in cls:
        return True, label
    if "out-of-stock" in cls:
        return False, label
    low = label.lower()
    if "нет в наличии" in low:
        return False, label
    if "в наличии" in low:
        return True, label
    return None, label


def _parse_search_tile(tile: _Node) -> dict[str, Any] | None:
    name_el = tile.find_first("a", classes=("products__name",))
    if name_el is None:
        return None
    title = name_el.text()
    href = name_el.attrs.get("href", "").strip()
    url = page_link(href, SITE_BASE, BIT28_HOSTS)
    slug = urllib.parse.urlsplit(url).path.strip("/") if url else ""
    if not title or not slug or "/" in slug:
        return None

    pid = ""
    sku = ""
    for inp in tile.find_all("input"):
        iname = inp.attrs.get("name", "")
        ival = inp.attrs.get("value", "").strip()
        if iname == "product_id" and _BARE_DIGITS_RE.fullmatch(ival):
            pid = ival
        elif iname == "sku_id" and _BARE_DIGITS_RE.fullmatch(ival) and not sku:
            sku = ival

    if not pid:
        for btn in tile.find_all("button"):
            opts = btn.attrs.get("data-options", "")
            if opts:
                try:
                    data = json.loads(opts)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and _BARE_DIGITS_RE.fullmatch(str(data.get("id", ""))):
                    pid = str(data["id"])
                    break

    sku_span = tile.find_first("span", classes=("products__sku",))
    if sku_span is not None and sku_span.text():
        sku = sku_span.text()

    brand = ""
    warranty = ""
    for feat in tile.find_all("div", classes=("pr-features__item",)):
        fname = feat.find_first(classes=("pr-features__name",))
        fval = feat.find_first(classes=("pr-features__value",))
        if fname is None or fval is None:
            continue
        key = fname.text(skip_classes=frozenset({"tooltip", "tooltip__content"})).rstrip(": ").lower()
        val = fval.text()
        if key == "бренд" and val:
            brand = val
        elif key == "гарантия" and val:
            warranty = val

    stock_node = tile.find_first(classes=("stock",))
    in_stock, availability_text = _stock_from_node(stock_node)

    # Read prices STRICTLY from the tile's footer price container, never from bonus tooltips.
    price_rub: float | None = None
    price_old_rub: float | None = None
    price_raw = ""
    price_box = tile.find_first(classes=("products__footer-meta--price",))
    if price_box is not None:
        price_el = price_box.find_first(classes=("js-product-price",)) or price_box.find_first(
            classes=("prices__price",)
        )
        if price_el is not None:
            raw_p = price_el.text()
            if raw_p:
                price_rub = R.coerce_price(raw_p)
                if price_rub is None:
                    price_raw = raw_p
        cmp_el = price_box.find_first(classes=("js-product-compare-price",)) or price_box.find_first(
            classes=("prices__compare",)
        )
        if cmp_el is not None:
            price_old_rub = _parse_compare_price(cmp_el.text())

    bonus_points: int | None = None
    bonus_wrap = tile.find_first(classes=("bonus__wrap",))
    if bonus_wrap is not None:
        bmatch = _BONUS_RE.search(bonus_wrap.text())
        if bmatch:
            bonus_points = R.coerce_int(bmatch.group(1))

    review_count: int | None = None
    comment_el = tile.find_first(classes=("products__comment",))
    if comment_el is not None:
        review_count = R.coerce_int(comment_el.text())

    rating: float | None = None
    rate_el = tile.find_first(classes=("products__rate",))
    if rate_el is not None:
        is_empty_star = rate_el.find_first(classes=("star-empty",)) is not None
        parsed_rating = R.coerce_rating(rate_el.text())
        if parsed_rating is not None and not (is_empty_star and (review_count or 0) == 0 and parsed_rating == 0.0):
            rating = parsed_rating

    image = ""
    img_wrap = tile.find_first(classes=("products__img-wrap",))
    if img_wrap is not None:
        for img in img_wrap.find_all("img"):
            image = _clean_image_url(img.attrs.get("src", "")) or _clean_image_url(img.attrs.get("data-m28-src", ""))
            if image:
                break

    return {
        "product_id": pid,
        "sku": sku,
        "slug": slug,
        "title": title,
        "brand": brand,
        "warranty": warranty,
        "price_rub": price_rub,
        "price_old_rub": price_old_rub,
        "price_kind": "cash" if price_rub is not None else None,
        "price_raw": price_raw,
        "bonus_points": bonus_points,
        "in_stock": in_stock,
        "availability_text": availability_text,
        "rating": rating,
        "review_count": review_count,
        "url": url,
        "image": image,
    }


def _parse_pagination(tree: _Node, current_page: int) -> tuple[int | None, bool]:
    pag = tree.find_first(classes=("pagination",))
    if pag is None:
        return None, False
    max_page = current_page
    has_next = False
    for anchor in pag.find_all("a"):
        href = anchor.attrs.get("href", "")
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
        page_vals = qs.get("page")
        if page_vals:
            num = R.coerce_int(page_vals[0])
            if num is not None and num > max_page:
                max_page = num
        if anchor.text() in {"→", "»", "Далее"}:
            has_next = True
    return max_page, (has_next or current_page < max_page)


# START_CONTRACT: parse_search
# PURPOSE: Parse 28BIT /search/?query=... SSR HTML into search metadata, pagination and tiles.
# INPUTS: Raw HTML text and requested 1-based page number.
# OUTPUTS: Dict with status, query, total_available, page_count, has_next_page and items list.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_search
def parse_search(html: str, *, page: int = 1) -> dict[str, Any]:
    """Parse 28BIT's server-rendered search page."""
    if looks_like_challenge(html):
        return {"status": ParseStatus.CHALLENGE, "query": "", "total_available": None, "items": []}

    tree = _parse_tree(html)
    container = tree.find_first(classes=("products-items",)) or tree.find_first(classes=("filters-result",))
    if container is None:
        return {"status": ParseStatus.NO_CONTENT, "query": "", "total_available": None, "items": []}

    h1 = container.find_first("h1")
    h1_text = h1.text() if h1 is not None else ""
    echo_match = _QUERY_ECHO_RE.search(h1_text)
    query = echo_match.group(1) if echo_match else ""

    total_available: int | None = None
    total_el = container.find_first(classes=("filters-result__title",))
    if total_el is not None:
        tmatch = _TOTAL_RE.search(total_el.text())
        if tmatch:
            total_available = R.coerce_int(tmatch.group(1))

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for tile in container.find_all("div", classes=("products__item",)):
        parsed = _parse_search_tile(tile)
        if parsed is None:
            continue
        dedupe_key = parsed["product_id"] or parsed["slug"]
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        items.append(parsed)

    if not items:
        if container.find_first(classes=("notfound",)) is not None or total_available == 0:
            return {
                "status": ParseStatus.EMPTY_RESULTS,
                "query": query,
                "total_available": 0,
                "page_count": 0,
                "has_next_page": False,
                "items": [],
            }
        return {"status": ParseStatus.NO_CONTENT, "query": query, "total_available": total_available, "items": []}

    page_count, has_next_page = _parse_pagination(container, page)
    if page_count is None:
        page_count = 1
    return {
        "status": ParseStatus.OK,
        "query": query,
        "total_available": total_available if total_available is not None else len(items),
        "page_count": page_count,
        "has_next_page": has_next_page,
        "items": items,
    }


# END_BLOCK_SEARCH_PARSER


# START_BLOCK_CARD_PARSER
def _strip_html_text(raw: str) -> str:
    if not raw:
        return ""
    unescaped = html_lib.unescape(raw)
    spaced = _BR_RE.sub(" ", unescaped)
    plain = _HTML_TAG_RE.sub(" ", spaced)
    return " ".join(plain.split())


def _extract_card_ids(form: _Node) -> tuple[str, str]:
    pid = ""
    sku = ""
    for inp in form.find_all("input"):
        iname = inp.attrs.get("name", "")
        ival = inp.attrs.get("value", "").strip()
        if iname == "product_id" and _BARE_DIGITS_RE.fullmatch(ival) and not pid:
            pid = ival
        elif iname == "sku_id" and _BARE_DIGITS_RE.fullmatch(ival) and not sku:
            sku = ival
    if not pid:
        for el in form.iter_elements():
            candidate = el.attrs.get("data-product-id", "").strip()
            if _BARE_DIGITS_RE.fullmatch(candidate):
                pid = candidate
                break
    if not sku:
        for el in form.find_all("div", classes=("stocks__sku",)):
            for cls in el.classes:
                m = _SKU_STOCK_RE.match(cls)
                if m:
                    sku = m.group(1)
                    break
            if sku:
                break
    return pid, sku


def _extract_card_specs(tree: _Node, form: _Node) -> dict[str, str]:
    specs: dict[str, str] = {}
    skip_cls = frozenset({"tooltip", "tooltip__content"})
    tab = tree.find_by_id("product-tab-features")
    if tab is not None:
        for item in tab.find_all("div", classes=("features__item",)):
            name_node = item.find_first(classes=("features__name-bg",)) or item.find_first(classes=("features__name",))
            val_node = item.find_first(classes=("features__value",))
            if name_node is None or val_node is None:
                continue
            key = name_node.text(skip_classes=skip_cls).rstrip(": ")
            val = val_node.text()
            if key and val and key not in specs:
                specs[key] = val

    for item in form.find_all("div", classes=("pr-features__item",)):
        name_node = item.find_first(classes=("pr-features__name",))
        val_node = item.find_first(classes=("pr-features__value",))
        if name_node is None or val_node is None:
            continue
        key = name_node.text(skip_classes=skip_cls).rstrip(": ")
        val = val_node.text()
        if key and val and key not in specs:
            specs[key] = val
    return specs


def _extract_schema_metadata(tree: _Node) -> dict[str, Any]:
    """Read description, brand, aggregate rating and author-free reviews from schema.org microdata."""
    meta: dict[str, Any] = {
        "brand": "",
        "description": "",
        "rating": None,
        "review_count": None,
        "reviews": [],
    }
    product_node: _Node | None = None
    for el in tree.iter_elements():
        if "schema.org/product" in el.attrs.get("itemtype", "").lower():
            product_node = el
            break
    if product_node is None:
        return meta

    for child in product_node.children:
        if isinstance(child, _Node) and child.tag == "meta" and child.attrs.get("itemprop") == "description":
            meta["description"] = _strip_html_text(child.attrs.get("content", ""))
            break

    for el in product_node.iter_elements():
        itemtype = el.attrs.get("itemtype", "").lower()
        if "schema.org/brand" in itemtype and not meta["brand"]:
            m = el.find_first("meta")
            if m is not None and m.attrs.get("itemprop") == "name":
                meta["brand"] = m.attrs.get("content", "").strip()
        elif "schema.org/aggregaterating" in itemtype:
            for m in el.find_all("meta"):
                prop = m.attrs.get("itemprop", "")
                if prop == "ratingValue":
                    meta["rating"] = R.coerce_rating(m.attrs.get("content", ""))
                elif prop == "reviewCount":
                    meta["review_count"] = R.coerce_int(m.attrs.get("content", ""))
        elif "schema.org/review" in itemtype and el.attrs.get("itemprop") == "review":
            # R-NO-PERSONAL-DATA: intentionally never read itemprop="author".
            r_rating: int | None = None
            r_date = ""
            r_comment = ""
            for m in el.find_all("meta"):
                prop = m.attrs.get("itemprop", "")
                if prop == "ratingValue":
                    r_rating = R.coerce_int(m.attrs.get("content", ""))
                elif prop == "datePublished":
                    r_date = m.attrs.get("content", "").strip()
                elif prop == "description":
                    r_comment = _strip_html_text(m.attrs.get("content", ""))
            if r_comment or r_rating is not None:
                meta["reviews"].append({"rating": r_rating, "date": r_date, "comment": r_comment})

    if meta["review_count"] == 0 and meta["rating"] == 0.0:
        meta["rating"] = None
    return meta


def _extract_payment_summary(tree: _Node) -> str:
    pay_tab = tree.find_by_id("product-tab-user-block-4")
    if pay_tab is None:
        return ""
    first_content = pay_tab.find_first(classes=("up-accordion__content",))
    if first_content is not None:
        return first_content.text()
    return pay_tab.text()[:240]


def _classify_price_kind(price_rub: float | None, payment_summary: str) -> str | None:
    if price_rub is None:
        return None
    low = payment_summary.lower()
    if not low or ("наличн" in low and ("недоступн" in low or "только наличн" in low)):
        return "cash"
    return "regular"


# START_CONTRACT: parse_card
# PURPOSE: Parse 28BIT product card HTML into visible pricing, payment terms, stock, specs and reviews.
# INPUTS: Raw HTML text, product slug and canonical URL.
# OUTPUTS: Dict with status and card fields; out-of-stock cards never borrow stale schema.org prices.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_card
def parse_card(html: str, *, slug: str = "", url: str = "") -> dict[str, Any]:
    """Parse 28BIT's server-rendered product card page."""
    if looks_like_challenge(html):
        return {"status": ParseStatus.CHALLENGE}

    tree = _parse_tree(html)
    form = tree.find_by_id("js-product-form")
    if form is None:
        return {"status": ParseStatus.NO_CONTENT}

    h1 = form.find_first("h1")
    title = h1.text() if h1 is not None else ""
    product_id, sku = _extract_card_ids(form)

    # Read prices STRICTLY from the visible buy panel, NEVER stale hidden schema.org/Offer
    # and NEVER optional paid services (.up-service) or bonus tooltips.
    price_rub: float | None = None
    price_old_rub: float | None = None
    price_raw = ""
    price_box = form.find_first(classes=("m28-product-buy-panel__prices",))
    if price_box is not None:
        price_el = price_box.find_first(classes=("js-product-price",)) or price_box.find_first(
            classes=("pr-prices__price",)
        )
        if price_el is not None:
            raw_p = price_el.text()
            if raw_p:
                price_rub = R.coerce_price(raw_p)
                if price_rub is None:
                    price_raw = raw_p
        cmp_el = price_box.find_first(classes=("js-product-compare-price",)) or price_box.find_first(
            classes=("pr-prices__compare",)
        )
        if cmp_el is not None:
            price_old_rub = _parse_compare_price(cmp_el.text())

    stock_wrap = form.find_first(classes=("m28-product-buy-panel__stock",))
    stock_node = (
        stock_wrap.find_first(classes=("stock",)) if stock_wrap is not None else form.find_first(classes=("stock",))
    )
    in_stock, availability_text = _stock_from_node(stock_node)

    pickup_discount_rub: float | None = None
    disc_el = form.find_first(classes=("m28-discount__benefit",))
    if disc_el is not None:
        cleaned_disc = _BENEFIT_PREFIX_RE.sub("", disc_el.text()).strip()
        pickup_discount_rub = R.coerce_price(cleaned_disc)

    bonus_points: int | None = None
    bonus_box = form.find_first(classes=("js-product-bonus",))
    if bonus_box is not None and not _DISPLAY_NONE_RE.search(bonus_box.attrs.get("style", "")):
        bnum = bonus_box.find_first(classes=("js-product-bonus-num",))
        if bnum is not None:
            bmatch = _BONUS_RE.search(bnum.text())
            bonus_points = R.coerce_int(bmatch.group(1) if bmatch else bnum.text().lstrip("+ "))

    delivery_el = form.find_first(classes=("m28-deliveryinfo",))
    delivery_text = delivery_el.attrs.get("data-value", "").strip() if delivery_el is not None else ""

    specs = _extract_card_specs(tree, form)
    schema = _extract_schema_metadata(tree)
    payment_summary = _extract_payment_summary(tree)
    price_kind = _classify_price_kind(price_rub, payment_summary)

    image = ""
    for img in tree.find_all("img"):
        src = img.attrs.get("src", "")
        if "/wa-data/public/shop/products/" in src:
            image = _clean_image_url(src)
            if image:
                break

    canonical_url = page_link(url, SITE_BASE, BIT28_HOSTS) or (f"{SITE_BASE}/{slug}/" if slug else "")
    return {
        "status": ParseStatus.OK,
        "product_id": product_id,
        "sku": sku,
        "slug": slug,
        "title": title,
        "brand": specs.get("Бренд") or schema["brand"],
        "warranty": specs.get("Гарантия", ""),
        "mpn": specs.get("Код производителя", ""),
        "description": schema["description"],
        "price_rub": price_rub,
        "price_old_rub": price_old_rub,
        "price_kind": price_kind,
        "price_raw": price_raw,
        "pickup_discount_rub": pickup_discount_rub,
        "bonus_points": bonus_points,
        "payment_summary": payment_summary,
        "in_stock": in_stock,
        "availability_text": availability_text,
        "delivery_text": delivery_text,
        "rating": schema["rating"],
        "review_count": schema["review_count"],
        "specs": specs,
        "reviews": schema["reviews"],
        "url": canonical_url,
        "image": image,
    }


# END_BLOCK_CARD_PARSER
