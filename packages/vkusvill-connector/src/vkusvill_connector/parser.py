"""Pure HTML parser for VkusVill (vkusvill.ru) search and product card pages.

No network, no asyncio, no FastMCP — pure functions tested directly against
trimmed real captures so upstream markup drift surfaces offline.

Key upstream behaviours encoded here (verified live 2026-12-03):
  1. **Multi-buy orange price trap («Оранжевый ценник» / ``ОЦ``):** when VkusVill
     offers a bulk discount (e.g. ``При покупке от 2 шт по 06.12``), the primary
     badge ``.Price--label`` AND JSON-LD ``offers.price`` carry the conditional
     bulk price (e.g. 72 ₽), while ``.Price._last`` carries the real single-unit
     price (82 ₽). This parser keeps single-unit ``price_rub = 82.0`` and puts
     the conditional bulk price into ``wholesale_price_rub = 72.0`` (with
     ``old_price_rub = None``). Conditional card/green prices stay in
     ``card_price_rub`` and never promote into ``price_rub``.
  2. **Variable-weight pre-cut trap (e.g. cheese ``~100 г``):** VkusVill shows
     the piece price ``340.90 руб/шт`` in ``.Price--label`` and ``3 409 ₽/кг``
     in ``ProductCard__linkWeight`` / ``Product__headWeightQ``, while JSON-LD
     ``offers.price`` and hidden ``js-datalayer-catalog-list-price`` carry the
     per-kg number (``3409``). Reading the displayed price block keeps piece
     price and per-kg ``unit_price_rub`` strictly honest.
  3. **Lazy skeleton cards & related carousels:** search pages can include empty
     ``ProductCardLazyView`` skeleton divs, and product cards include ~20
     related ``ProductCard`` tiles in ``VV26_ProductRecomSlider``. Search skips
     skeletons and scopes to ``#section_lvl2``; cards scope strictly to
     ``Product__col--content`` and ignore JSON-LD ``review`` authors (zero PII).
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse VkusVill search listings and product cards purely from UTF-8 HTML.
# SCOPE: Slug/URL host validation, challenge detection, price-role/unit separation, scoped search & purchase-control stock, card identity.
# DEPENDS: stdlib enum,html,html.parser,json,math,re,typing,urllib.parse; mcp_core.kit, mcp_core.resilience.
# LINKS: M-VKUSVILL; M-VKUSVILL-PARSER; R-VKUSVILL-CONNECTOR.prices; R-VKUSVILL-CONNECTOR.isolation; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ParseStatus: Enumerate search/card parse outcomes (OK, EMPTY, NO_PRODUCTS_FOUND, EMPTY_CARD, CAPTCHA).
# extract_slug: Host- and shape-validate a VkusVill product slug or /goods/<slug>/ URL.
# card_url: Build canonical https://vkusvill.ru/goods/<slug>/ URL.
# looks_like_captcha: Distinguish Qrator/WAF challenge walls from normal VkusVill markup.
# parse_weight_volume: Parse explicit package mass (g) or volume (ml) without guessing.
# parse_search: Extract search rows, price roles, units, pagination, and honest EMPTY status.
# parse_card: Extract scoped product card detail, price roles, weight/units, and KBJU nutrition.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import math
import re
import urllib.parse
from enum import StrEnum
from html.parser import HTMLParser
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

SITE_BASE = "https://vkusvill.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("vkusvill.ru", "www.vkusvill.ru")
IMAGE_HOSTS: tuple[str, ...] = ("img.vkusvill.ru", "vkusvill.ru", "www.vkusvill.ru")

# Real VkusVill product slugs always end in -<positive-integer-id> (category paths do not).
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,180}-[1-9][0-9]{0,11}$")
_GOODS_PATH_RE = re.compile(r"^/goods/([a-z0-9][a-z0-9_-]{0,180}-[1-9][0-9]{0,11})/?$", re.IGNORECASE)
_PRODUCT_ID_RE = re.compile(r"[1-9][0-9]{0,11}")
_DIV_TAG_RE = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_OUT_OF_STOCK = ("нет в наличии", "раскупили", "товар закончился", "временно отсутствует")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_WHOLESALE_NOTICE_RE = re.compile(
    r"при\s+покупке\s+от\b|\bот\s+\d+(?:[.,]\d+)?\s*(?:шт|кг|г|уп|л)\b",
    re.IGNORECASE,
)
_CARD_NOTICE_RE = re.compile(
    r"зел[её]н(?:ый|ого|ым)|любим(?:ый|ого)\s+продукт|по\s+карте|карта\s+вкусвилл|по\s+подписке",
    re.IGNORECASE,
)
_PER_UNIT_PRICE_RE = re.compile(
    r"(\d{1,9}(?:[\s\u00a0\u2009\u202f]\d{1,3}){0,4}(?:[.,]\d{1,2})?)\s*(?:₽|руб\.?)\s*/\s*(100\s*г|кг|л|шт|г|мл)",
    re.IGNORECASE,
)
_WEIGHT_VOL_RE = re.compile(
    r"(?:^|[\s,(~≈])(~?\s*\d+(?:[.,]\d+)?)\s*(кг|гр\.?|г|мл|л)(?=$|[\s,.)/])",
    re.IGNORECASE,
)
_APPROX_WEIGHT_RE = re.compile(r"~\s*(\d+(?:[.,]\d+)?)\s*(кг|гр\.?|г|мл|л)\b", re.IGNORECASE)
_PRICE_UNIT_TAIL_RE = re.compile(r"/\s*(100\s*г|кг|шт|уп|л|г|мл)\s*$", re.IGNORECASE)

# Genuine Qrator / WAF / anti-bot challenge markers only.
_CAPTCHA_MARKERS: tuple[str, ...] = (
    "__qrator",
    "qauth_utm",
    "qrator_jsr",
    "cf-browser-verification",
    "challenge-platform",
    "__cf_chl_opt",
    "ddos-guard",
    "smartcaptcha",
    'id="challenge-form"',
    "just a moment...",
    "проверка браузера",
)


class ParseStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    NO_PRODUCTS_FOUND = "no_products_found"
    EMPTY_CARD = "empty_card"
    MISMATCHED_CARD = "mismatched_card"
    CAPTCHA = "captcha"


# START_BLOCK_URL_VALIDATION


def extract_slug(slug_or_url: str) -> str | None:
    """Validate and return a lowercase VkusVill product slug (``<name>-<id>``), or None."""
    if not isinstance(slug_or_url, str):
        return None
    raw = slug_or_url.strip()
    if not raw or "\\" in raw or _CTRL_RE.search(raw):
        return None
    low = raw.lower()
    if _SLUG_RE.fullmatch(low):
        return low
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        path = parts.path
    elif url_on_hosts(raw, ALLOWED_HOSTS, allow_schemeless=True):
        parsed = parts if parts.scheme else urllib.parse.urlsplit("https://" + raw)
        host = parsed.hostname or ""
        if parsed.username is not None or parsed.password is not None or not host:
            return None
        if host.startswith(".") or host.endswith(".") or ".." in host:
            return None
        path = parsed.path
    else:
        return None
    match = _GOODS_PATH_RE.fullmatch(path)
    if not match:
        return None
    slug = match.group(1).lower()
    return slug if _SLUG_RE.fullmatch(slug) else None


def product_id_from_slug(slug: str) -> str:
    """Return the trailing positive numeric ID from an already-validated slug."""
    if "-" not in slug:
        return ""
    tail = slug.rsplit("-", 1)[-1]
    return tail if tail.isdigit() and int(tail) > 0 else ""


def card_url(slug: str) -> str:
    """Canonical VkusVill product page URL for an already-validated slug."""
    return f"{SITE_BASE}/goods/{slug}/"


# END_BLOCK_URL_VALIDATION
# START_BLOCK_HTML_HELPERS


def _clean_text(fragment: str) -> str:
    """Strip HTML tags, decode entities, and collapse whitespace."""
    if not fragment:
        return ""
    text = html_lib.unescape(_HTML_TAG_RE.sub(" ", fragment))
    return _WS_RE.sub(" ", text).strip()


def _extract_balanced_div(html: str, start_idx: int) -> str | None:
    """Return the balanced ``<div>...</div>`` starting at ``start_idx``, or None."""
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


def _extract_div_blocks_by_class(html: str, class_prefix: str) -> list[str]:
    """Extract every balanced ``<div class="class_prefix...">`` block linearly."""
    blocks: list[str] = []
    marker = f'<div class="{class_prefix}'
    pos = 0
    while True:
        idx = html.find(marker, pos)
        if idx == -1:
            break
        end_cls = idx + len(marker)
        if end_cls < len(html) and html[end_cls] not in (" ", '"'):
            pos = end_cls
            continue
        block = _extract_balanced_div(html, idx)
        if block is None:
            break
        blocks.append(block)
        pos = idx + len(block)
    return blocks


def _extract_span_content(block: str, class_token: str) -> str:
    """Extract inner HTML of the first ``<span ... class="... class_token ...">...</span>`` (nested spans safe)."""
    m = re.search(rf'<span\b[^>]*class=["\'][^"\']*\b{re.escape(class_token)}\b[^"\']*["\'][^>]*>', block, re.I)
    if not m:
        return ""
    span_re = re.compile(r"<(/?)span\b[^>]*>", re.I)
    depth = 0
    for sm in span_re.finditer(block, m.start()):
        if sm.group(1):
            depth -= 1
            if depth == 0:
                return block[m.end() : sm.start()]
        else:
            depth += 1
    return ""


def _image_url(raw: str) -> str:
    """Keep real VkusVill image URLs; drop inline data URIs and SVG placeholders."""
    cleaned = html_lib.unescape(raw or "").strip()
    if not cleaned or cleaned.startswith("data:") or cleaned.lower().endswith(".svg"):
        return ""
    return page_link(cleaned, SITE_BASE, IMAGE_HOSTS)


def _normalize_unit(raw: str) -> str:
    """Normalize a Russian pricing unit token ('шт', 'кг', '100 г', 'уп', 'л', 'г', 'мл')."""
    tok = _WS_RE.sub(" ", raw.strip().lower()).replace("гр.", "г").replace("гр", "г")
    if tok == "100г":
        return "100 г"
    return tok


def parse_weight_volume(text: str) -> tuple[float | None, float | None]:
    """Parse explicit mass in grams or volume in millilitres from a display weight string.

    Returns ``(weight_g, volume_ml)``. Refuses per-unit price strings (e.g. ``3 409 ₽/кг``)
    and packaging-only labels (e.g. ``1 уп``).
    """
    cleaned = html_lib.unescape(text or "").strip()
    if not cleaned or _PER_UNIT_PRICE_RE.search(cleaned):
        return None, None
    m = _WEIGHT_VOL_RE.search(cleaned)
    if not m:
        return None, None
    num_raw = m.group(1).lstrip("~").strip().replace(",", ".")
    if len(num_raw) > 20:
        return None, None
    try:
        val = float(num_raw)
    except (ValueError, OverflowError):
        return None, None
    if not math.isfinite(val) or val <= 0:
        return None, None
    unit = m.group(2).lower().rstrip(".")
    if unit in ("г", "гр"):
        return round(val, 2), None
    if unit == "кг":
        return round(val * 1000.0, 2), None
    if unit == "мл":
        return None, round(val, 2)
    if unit == "л":
        return None, round(val * 1000.0, 2)
    return None, None


def _parse_per_unit_price(text: str) -> tuple[float | None, str]:
    """Parse an explicit per-unit rate like ``3 409 ₽ / кг`` -> ``(3409.0, 'кг')``."""
    cleaned = html_lib.unescape(text or "").strip()
    m = _PER_UNIT_PRICE_RE.search(cleaned)
    if not m:
        return None, ""
    amount = R.coerce_price(m.group(1))
    if amount is None:
        return None, ""
    unit = _normalize_unit(m.group(2))
    if unit == "100 г":
        return round(amount * 10.0, 2), "кг"
    return amount, unit


def _derive_unit_price(
    price_rub: float | None,
    price_unit: str,
    explicit_unit_price: float | None,
    explicit_unit: str,
    weight_g: float | None,
    volume_ml: float | None,
) -> tuple[float | None, str]:
    """Resolve normalized per-kg or per-l unit price without inventing values."""
    if explicit_unit_price is not None and explicit_unit:
        return explicit_unit_price, explicit_unit
    if price_rub is None:
        return None, ""
    if price_unit == "кг":
        return price_rub, "кг"
    if price_unit == "л":
        return price_rub, "л"
    if price_unit == "100 г":
        return round(price_rub * 10.0, 2), "кг"
    if weight_g is not None and weight_g > 0:
        return round(price_rub / (weight_g / 1000.0), 2), "кг"
    if volume_ml is not None and volume_ml > 0:
        return round(price_rub / (volume_ml / 1000.0), 2), "л"
    return None, ""


def _coerce_macro(raw: Any) -> float | None:
    """Coerce a non-negative finite KBJU nutrition number (0.0 allowed for e.g. 0g carbs)."""
    if isinstance(raw, bool) or raw is None:
        return None
    text = html_lib.unescape(str(raw)).strip().replace(",", ".")
    if not text or len(text) > 20 or not re.fullmatch(r"\d+(?:\.\d+)?", text):
        return None
    val = float(text)
    return val if math.isfinite(val) and 0.0 <= val <= 1000.0 else None


def _extract_cart_price_attrs(block: str) -> tuple[str, str]:
    """Extract ``(data-log-price-name, data-is-green)`` from ``CartButton__content--add`` inside ``block``."""
    log_name = ""
    is_green = ""
    for btn_m in re.finditer(
        r'<button\b[^>]*class=["\'][^"\']*\bCartButton__content--add\b[^"\']*["\'][^>]*>', block, re.I
    ):
        btn_tag = btn_m.group(0)
        if not log_name:
            lp_m = re.search(r'data-log-price-name=["\']([^"\']*)["\']', btn_tag, re.I)
            if lp_m and lp_m.group(1).strip():
                log_name = lp_m.group(1).strip()
        if not is_green:
            gr_m = re.search(r'data-is-green=["\']([^"\']*)["\']', btn_tag, re.I)
            if gr_m and gr_m.group(1).strip():
                is_green = gr_m.group(1).strip()
        if log_name and is_green:
            break
    return log_name, is_green


def _ld_str(value: Any, *keys: str) -> str:
    """Flatten JSON-LD text without ever leaking Python list/dict repr()."""
    return _clean_text(R.flatten_text(value, *keys) or "")


def _clear_oos_prices(prices: dict[str, Any]) -> None:
    """Clear all price fields when an item is out of stock (R-NO-FABRICATION)."""
    prices["price_rub"] = None
    prices["wholesale_price_rub"] = None
    prices["card_price_rub"] = None
    prices["old_price_rub"] = None
    prices["price_text"] = ""
    prices["wholesale_price_text"] = ""
    prices["card_price_text"] = ""
    prices["old_price_text"] = ""


def looks_like_captcha(html: str) -> bool:
    """True when ``html`` is a Qrator/WAF bot-challenge wall rather than a VkusVill page."""
    if not html:
        return False
    low = html.lower()
    if any(
        anchor in low
        for anchor in (
            "productcards__list",
            "product__col--content",
            "vv23_searchpageemptyblock",
            'id="section_lvl2"',
        )
    ):
        return False
    return any(marker in low for marker in _CAPTCHA_MARKERS)


# END_BLOCK_HTML_HELPERS
# START_BLOCK_PRICE_ROLES


# START_CONTRACT: _extract_price_roles
# PURPOSE: Separate VkusVill everyday single-unit, bulk multi-buy (ОЦ), loyalty/green card, and struck old prices.
# INPUTS: Scoped price-block HTML plus optional CartButton log-price-name and data-is-green attributes.
# OUTPUTS: Dict with price_rub, wholesale_price_rub, wholesale_condition, card_price_rub, old_price_rub,
#          price_unit, promo_notice, and refused raw price text strings.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: _extract_price_roles
def _extract_price_roles(
    price_block: str,
    *,
    log_price_name: str = "",
    is_green_attr: str = "",
) -> dict[str, Any]:
    """Parse displayed VkusVill price spans while strictly isolating conditional prices."""
    label_inner = _extract_span_content(price_block, "Price--label")
    price_unit = ""
    primary_raw = ""
    if label_inner:
        cleaned_label = _clean_text(label_inner)
        unit_m = _PRICE_UNIT_TAIL_RE.search(cleaned_label)
        if unit_m:
            price_unit = _normalize_unit(unit_m.group(1))
            primary_raw = cleaned_label[: unit_m.start()].strip()
        else:
            primary_raw = cleaned_label
    primary_price = R.coerce_price(primary_raw) if primary_raw else None
    primary_refused = primary_raw if (primary_raw and primary_price is None) else ""

    last_inner = _extract_span_content(price_block, "_last")
    last_raw = ""
    if last_inner:
        cleaned_last = _clean_text(last_inner)
        last_unit_m = _PRICE_UNIT_TAIL_RE.search(cleaned_last)
        last_raw = cleaned_last[: last_unit_m.start()].strip() if last_unit_m else cleaned_last
    last_price = R.coerce_price(last_raw) if last_raw else None
    last_refused = last_raw if (last_raw and last_price is None) else ""

    notice_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProductCard__notice\b[^"\']*["\'][^>]*>', price_block, re.I)
    promo_notice = ""
    if notice_m:
        notice_div = _extract_balanced_div(price_block, notice_m.start()) or ""
        promo_notice = _clean_text(notice_div)

    lp_upper = (log_price_name or "").strip().upper()
    is_wholesale = bool(_WHOLESALE_NOTICE_RE.search(promo_notice)) or lp_upper.startswith("ОЦ,")
    is_card_only = (is_green_attr or "").strip().lower() in {"y", "1", "true"} or bool(
        _CARD_NOTICE_RE.search(promo_notice)
    )

    price_rub: float | None = None
    wholesale_price_rub: float | None = None
    wholesale_condition = ""
    card_price_rub: float | None = None
    old_price_rub: float | None = None
    price_refused = ""
    wholesale_refused = ""
    card_refused = ""
    old_refused = ""

    if is_wholesale:
        wholesale_price_rub = primary_price
        wholesale_condition = promo_notice
        wholesale_refused = primary_refused
        price_rub = last_price
        price_refused = last_refused
    elif is_card_only:
        card_price_rub = primary_price
        card_refused = primary_refused
        price_rub = last_price
        price_refused = last_refused
    else:
        price_rub = primary_price
        price_refused = primary_refused
        if last_price is not None and primary_price is not None and last_price > primary_price:
            old_price_rub = last_price
        elif last_refused:
            old_refused = last_refused

    return {
        "price_rub": price_rub,
        "wholesale_price_rub": wholesale_price_rub,
        "wholesale_condition": wholesale_condition,
        "card_price_rub": card_price_rub,
        "old_price_rub": old_price_rub,
        "price_unit": price_unit,
        "promo_notice": promo_notice,
        "price_text": price_refused,
        "wholesale_price_text": wholesale_refused,
        "card_price_text": card_refused,
        "old_price_text": old_refused,
    }


# END_BLOCK_PRICE_ROLES
# START_BLOCK_SEARCH_PARSER


def _parse_listing_item(block: str) -> dict[str, Any] | None:
    """Parse one ``div.ProductCard`` tile, dropping lazy-view skeletons."""
    if "ProductCardLazyView" in block:
        return None

    open_tag_end = block.find(">")
    open_tag = block[: open_tag_end + 1] if open_tag_end != -1 else block[:300]
    id_m = re.search(r'data-xmlid=["\'](\d+)["\']', open_tag, re.I) or re.search(
        r'data-id=["\'](\d+)["\']', open_tag, re.I
    )
    product_id = id_m.group(1) if id_m else ""

    link_m = re.search(
        r'<a\b[^>]*class=["\'][^"\']*\bProductCard__link\b[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>',
        block,
        re.I,
    ) or re.search(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*\bProductCard__link\b[^"\']*["\'][^>]*>',
        block,
        re.I,
    )
    href = html_lib.unescape(link_m.group(1)).strip() if link_m else ""
    if not href:
        img_link_m = re.search(r'href=["\'](/goods/[^"\']+)["\']', block, re.I)
        href = html_lib.unescape(img_link_m.group(1)).strip() if img_link_m else ""
    slug = extract_slug(href) or ""
    if not product_id and slug:
        product_id = product_id_from_slug(slug)
    url = card_url(slug) if slug else page_link(href, SITE_BASE, ALLOWED_HOSTS)

    title_raw = _extract_span_content(block, "js-product-v-tizer__title-text")
    title = _clean_text(title_raw)
    if not title and link_m:
        t_attr = re.search(r'\btitle=["\']([^"\']+)["\']', link_m.group(0), re.I)
        title = _clean_text(t_attr.group(1)) if t_attr else ""

    if not (title or slug):
        return None

    weight_span = _clean_text(_extract_span_content(block, "js-product-v-tizer__title-weight"))
    explicit_unit_price, explicit_unit = _parse_per_unit_price(weight_span)
    weight_text = "" if explicit_unit_price is not None else weight_span
    if not weight_text:
        approx_m = _APPROX_WEIGHT_RE.search(title)
        if approx_m:
            weight_text = f"~{approx_m.group(1)} {approx_m.group(2)}"
    weight_g, volume_ml = parse_weight_volume(weight_text)

    pb_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProductCard__priceBlock\b[^"\']*["\'][^>]*>', block, re.I)
    pb_html = _extract_balanced_div(block, pb_m.start()) or "" if pb_m else ""

    btn_m = re.search(r'<button\b[^>]*class=["\'][^"\']*\bCartButton__content--add\b[^"\']*["\'][^>]*>', block, re.I)
    log_price_name, is_green_attr = _extract_cart_price_attrs(block)

    prices = _extract_price_roles(
        pb_html,
        log_price_name=log_price_name,
        is_green_attr=is_green_attr,
    )
    unit_price_rub, unit_price_unit = _derive_unit_price(
        prices["price_rub"],
        prices["price_unit"],
        explicit_unit_price,
        explicit_unit,
        weight_g,
        volume_ml,
    )
    is_weighted = bool(prices["price_unit"] in ("кг", "100 г") or explicit_unit_price is not None)

    rt_m = re.search(
        r'<div\b[^>]*class=["\'][^"\']*\bProductCard__ratingText\b[^"\']*["\'][^>]*>(.*?)</div>', block, re.S | re.I
    )
    rating = R.coerce_rating(_clean_text(rt_m.group(1))) if rt_m else None

    labels: list[str] = []
    for lm in re.finditer(
        r'class=["\'][^"\']*\bProductCardLabel__Col\b[^"\']*["\'][^>]*>(.*?)</div>', block, re.S | re.I
    ):
        lbl = _clean_text(lm.group(1))
        if lbl and lbl not in labels:
            labels.append(lbl)

    low_blk = block.lower()
    in_stock: bool | None
    if any(tok in low_blk for tok in _OUT_OF_STOCK):
        in_stock = False
    elif btn_m is not None or "в корзину" in low_blk:
        in_stock = True
    else:
        in_stock = None

    if in_stock is False:
        _clear_oos_prices(prices)
        unit_price_rub = None
        unit_price_unit = ""

    img_tag_m = re.search(r'<img\b[^>]*class=["\'][^"\']*\bProductCard__imageImg\b[^"\']*["\'][^>]*>', block, re.I)
    image = ""
    if img_tag_m:
        img_tag = img_tag_m.group(0)
        src_m = re.search(r'\bdata-src=["\']([^"\']+)["\']', img_tag, re.I) or re.search(
            r'\bsrc=["\']([^"\']+)["\']', img_tag, re.I
        )
        if src_m:
            image = _image_url(src_m.group(1))

    return {
        "product_id": product_id,
        "slug": slug,
        "title": title,
        "price_rub": prices["price_rub"],
        "wholesale_price_rub": prices["wholesale_price_rub"],
        "wholesale_condition": prices["wholesale_condition"],
        "card_price_rub": prices["card_price_rub"],
        "old_price_rub": prices["old_price_rub"],
        "price_unit": prices["price_unit"],
        "unit_price_rub": unit_price_rub,
        "unit_price_unit": unit_price_unit,
        "weight_text": weight_text,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "is_weighted": is_weighted,
        "promo_notice": prices["promo_notice"],
        "labels": labels[:8],
        "in_stock": in_stock,
        "rating": rating,
        "url": url,
        "image": image,
        "price_text": prices["price_text"],
        "wholesale_price_text": prices["wholesale_price_text"],
        "card_price_text": prices["card_price_text"],
        "old_price_text": prices["old_price_text"],
    }


# START_CONTRACT: parse_search
# PURPOSE: Parse VkusVill /search/ HTML into structured grocery rows, pagination, and honest empty status.
# INPUTS: Raw UTF-8 HTML text and requested 1-based page number.
# OUTPUTS: Dict with status, items, total, page, page_count, has_next_page.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_search
def parse_search(html: str, *, page: int = 1) -> dict[str, Any]:
    """Parse VkusVill ``/search/?q=...`` HTML into items and pagination metadata."""
    if looks_like_captcha(html):
        return {
            "status": ParseStatus.CAPTCHA,
            "items": [],
            "total": None,
            "page": page,
            "page_count": None,
            "has_next_page": False,
        }

    if "VV23_SearchPageEmptyBlock" in html or re.search(r"Ничего\s+не\s+найдено\s+по(?:&nbsp;|\s)+запросу", html, re.I):
        return {
            "status": ParseStatus.EMPTY,
            "items": [],
            "total": 0,
            "page": page,
            "page_count": 0,
            "has_next_page": False,
        }

    total_m = re.search(
        r'<input\b[^>]*id=["\']js-catalog-page-param-total-products["\'][^>]*value=["\']([^"\']*)["\']',
        html,
        re.I,
    ) or re.search(
        r'<input\b[^>]*value=["\']([^"\']*)["\'][^>]*id=["\']js-catalog-page-param-total-products["\']',
        html,
        re.I,
    )
    total = R.coerce_int(total_m.group(1)) if total_m else None

    pag_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProductCards__Pagination\b[^"\']*["\'][^>]*>', html, re.I)
    pag_block = _extract_balanced_div(html, pag_m.start()) or "" if pag_m else ""
    has_next_attr = bool(pag_m and re.search(r'data-next-page=["\']Y["\']', pag_m.group(0), re.I))

    page_count: int | None = None
    if pag_block:
        page_nums = [int(n) for n in re.findall(r'data-page=["\'](\d{1,6})["\']', pag_block) if int(n) > 0]
        if page_nums:
            page_count = max(page_nums)
    if page_count is None and total is not None and total > 0:
        page_count = max(1, math.ceil(total / 24))

    # Scope strictly to the primary search list container (#section_lvl2) when present.
    list_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProductCards__list\b[^"\']*["\'][^>]*>', html, re.I)
    scope_html = (_extract_balanced_div(html, list_m.start()) or html) if list_m else html

    raw_blocks = _extract_div_blocks_by_class(scope_html, "ProductCard")
    items: list[dict[str, Any]] = []
    for block in raw_blocks:
        parsed = _parse_listing_item(block)
        if parsed is not None:
            items.append(parsed)

    if not items:
        if page_count is not None and page > page_count:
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

    if page_count is None:
        page_count = page + 1 if has_next_attr else page
    has_next = bool(has_next_attr or (page_count is not None and page < page_count))
    return {
        "status": ParseStatus.OK,
        "items": items,
        "total": total if total is not None else len(items),
        "page": page,
        "page_count": page_count,
        "has_next_page": has_next,
    }


# END_BLOCK_SEARCH_PARSER
# START_BLOCK_CARD_PARSER


def _extract_jsonld_objects(html: str) -> tuple[dict[str, Any], str]:
    """Return ``(product_ld, breadcrumb_category)`` in linear time, never reading review authors."""
    product_ld: dict[str, Any] = {}
    category = ""
    low = html.lower()
    pos = 0
    open_re = re.compile(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>', re.I)
    while True:
        m = open_re.search(html, pos)
        if not m:
            break
        end = low.find("</script>", m.end())
        if end == -1:
            break
        pos = end + len("</script>")
        raw = html[m.end() : end].strip()
        if not raw or len(raw) > 500_000:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            ntype = str(node.get("@type") or "")
            if ntype == "Product" and not product_ld:
                product_ld = node
            elif ntype == "BreadcrumbList" and not category:
                elems = node.get("itemListElement")
                if isinstance(elems, list) and len(elems) >= 2:
                    # Last entry is the product itself; penultimate is the leaf category.
                    cand = elems[-2]
                    if isinstance(cand, dict):
                        category = _ld_str(cand.get("name"))
    return product_ld, category


def _parse_additional_properties(props: Any) -> dict[str, Any]:
    """Extract nutrition (KBJU), composition, shelf life, storage, and weight from JSON-LD properties."""
    out: dict[str, Any] = {
        "weight_prop": "",
        "composition": "",
        "shelf_life": "",
        "storage_conditions": "",
        "kcal_100g": None,
        "proteins_100g": None,
        "fats_100g": None,
        "carbs_100g": None,
    }
    if not isinstance(props, list):
        return out
    for entry in props:
        if not isinstance(entry, dict):
            continue
        label = _ld_str(entry.get("name")).lower()
        val = _ld_str(entry.get("value"))
        if not label or not val:
            continue
        if "вес/объем" in label or "вес/объём" in label:
            out["weight_prop"] = val
        elif label == "состав":
            out["composition"] = val[:800]
        elif label.startswith("годен"):
            out["shelf_life"] = val[:300]
        elif "условия хранения" in label:
            out["storage_conditions"] = val[:400]
        elif "ккал" in label and out["kcal_100g"] is None:
            out["kcal_100g"] = _coerce_macro(val)
        elif "белки" in label and out["proteins_100g"] is None:
            out["proteins_100g"] = _coerce_macro(val)
        elif "жиры" in label and out["fats_100g"] is None:
            out["fats_100g"] = _coerce_macro(val)
        elif "углеводы" in label and out["carbs_100g"] is None:
            out["carbs_100g"] = _coerce_macro(val)
        elif "пищевая" in label and "100 г" in label:
            # Some items pack KBJU in one combined string: 'белки 31 г, жиры 28 г, углеводы 0 г; 376 ккал'
            for key, pat in (
                ("proteins_100g", r"белк\w*\s*[:\-–]?\s*(\d+(?:[.,]\d+)?)"),
                ("fats_100g", r"жир\w*\s*[:\-–]?\s*(\d+(?:[.,]\d+)?)"),
                ("carbs_100g", r"углевод\w*\s*[:\-–]?\s*(\d+(?:[.,]\d+)?)"),
                ("kcal_100g", r"(\d+(?:[.,]\d+)?)\s*ккал"),
            ):
                if out[key] is None:
                    mm = re.search(pat, val, re.I)
                    if mm:
                        out[key] = _coerce_macro(mm.group(1))
    return out


class _MainCartStock(HTMLParser):
    """Read only the current product's purchase control, not favourites or recommendations."""

    _VOID_TAGS = frozenset(
        ["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]
    )

    def __init__(self, product_id: str) -> None:
        super().__init__()
        self.product_id = product_id
        self.unavailable = False
        self.available = False
        self._stack: list[tuple[str, str]] = []
        self._label: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Keep the visibility and product scope of every non-void ancestor.
        if tag in self._VOID_TAGS:
            return
        scope = self._stack[-1][1] if self._stack else ""
        data = dict(attrs)
        classes = (data.get("class") or "").split()
        if (
            scope == "ignore"
            or tag in {"template", "noscript", "script", "style"}
            or "hidden" in data
            or (data.get("aria-hidden") or "").lower() == "true"
            or {"hidden", "_hidden", "ProductCard", "VV26_ProductRecomSlider"}.intersection(classes)
            or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", data.get("style") or "", re.I)
            or any(
                data.get(key) and data[key] != self.product_id for key in ("data-product-id", "data-xmlid", "data-id")
            )
        ):
            scope = "ignore"
        elif tag == "div" and "ProductLkBtns" in classes and "_detail" in classes:
            scope = "detail"
        elif tag == "div" and scope == "detail" and "_basket" in classes and "CartButton" in classes:
            scope = "basket"
        elif (scope == "basket" and tag == "button" and "CartButton__content--add" in classes) or (
            scope in {"detail", "basket"} and tag in {"div", "span"} and "Product__availability" in classes
        ):
            scope = "label"
            self._label.clear()
        self._stack.append((tag, scope))

    def handle_data(self, data: str) -> None:
        if self._stack and self._stack[-1][1] == "label":
            self._label.append(data)

    def handle_endtag(self, tag: str) -> None:
        idx = next((i for i in range(len(self._stack) - 1, -1, -1) if self._stack[i][0] == tag), -1)
        if idx == -1:
            return
        _, scope = self._stack[idx]
        del self._stack[idx:]
        parent_scope = self._stack[-1][1] if self._stack else ""
        # Nested or unclosed inline spans can split the label. Decide when its outer control closes.
        if scope == "label" and parent_scope in {"detail", "basket"}:
            label = _WS_RE.sub(" ", " ".join(self._label)).strip().casefold()
            if label in _OUT_OF_STOCK:
                self.unavailable = True
            elif tag == "button" and parent_scope == "basket" and label == "в корзину":
                self.available = True


def _stock_from_schema(availability_url: str) -> tuple[bool | None, str]:
    """Map schema.org availability URI to ``(in_stock, availability_label)``."""
    low = availability_url.strip().lower()
    if not low:
        return None, ""
    if low.endswith(("/instock", "/limitedavailability", "/onlineonly", "/instoreonly")):
        return True, "В наличии"
    if low.endswith(("/soldout", "/outofstock", "/discontinued", "/preorder", "/backorder")):
        return False, "Нет в наличии"
    return None, ""


def _extract_card_weight_and_unit(
    col_html: str,
    col_open: str,
    title: str,
    weight_prop: str,
    prices: dict[str, Any],
) -> tuple[str, float | None, float | None, float | None, str, bool]:
    """Resolve card weight/volume, normalized unit price, and weighted-item flag."""
    hw_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProduct__headWeightQ\b[^"\']*["\'][^>]*>', col_html, re.I)
    hw_html = (_extract_balanced_div(col_html, hw_m.start()) or "") if hw_m else ""
    hw_text = _clean_text(hw_html)
    explicit_unit_price, explicit_unit = _parse_per_unit_price(hw_text)
    is_var_weighted = "весовой товар" in hw_text.lower() or explicit_unit_price is not None

    weight_text = weight_prop
    if not weight_text and hw_text and not is_var_weighted:
        weight_text = hw_text
    if not weight_text:
        approx_m = _APPROX_WEIGHT_RE.search(title)
        if approx_m:
            weight_text = f"~{approx_m.group(1)} {approx_m.group(2)}"
    weight_g, volume_ml = parse_weight_volume(weight_text)
    unit_price_rub, unit_price_unit = _derive_unit_price(
        prices["price_rub"],
        prices["price_unit"],
        explicit_unit_price,
        explicit_unit,
        weight_g,
        volume_ml,
    )
    data_unit_m = re.search(r'data-unit=["\']([^"\']*)["\']', col_open, re.I)
    data_unit = _normalize_unit(data_unit_m.group(1)) if data_unit_m else ""
    is_weighted = bool(is_var_weighted or prices["price_unit"] in ("кг", "100 г") or data_unit == "кг")
    return weight_text, weight_g, volume_ml, unit_price_rub, unit_price_unit, is_weighted


class _CardOpenAttributes(HTMLParser):
    """Read actual attributes of the scoped main product div, not strings in other attributes."""

    def __init__(self, open_tag: str) -> None:
        super().__init__()
        self.values: dict[str, str | None] = {}
        self.feed(open_tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "div":
            self.values = dict(attrs)


def _card_ids_from_markup(col_open: str, ld_url: str, ld_slug: str) -> set[str]:
    attrs = _CardOpenAttributes(col_open).values
    ids = {
        value
        for key in ("data-xmlid", "data-id")
        if (value := (attrs.get(key) or "").strip()) and _PRODUCT_ID_RE.fullmatch(value)
    }
    # A validated same-source Product URL is evidence; an arbitrary JSON-LD SKU is not.
    if (ld_url.startswith("/") or url_on_hosts(ld_url, ALLOWED_HOSTS, allow_schemeless=True)) and (
        url_id := product_id_from_slug(ld_slug)
    ):
        ids.add(url_id)
    return ids


# START_CONTRACT: parse_card
# PURPOSE: Parse one VkusVill /goods/<slug>/ card strictly inside Product__col--content plus JSON-LD metadata.
# INPUTS: Raw UTF-8 card HTML and optional canonical slug.
# OUTPUTS: MISMATCHED_CARD if the body proves a different product ID; otherwise typed card fields with price roles kept separate.
# SIDE_EFFECTS: None (pure function).
# END_CONTRACT: parse_card
def parse_card(html: str, *, slug: str = "") -> dict[str, Any]:
    """Parse a VkusVill ``/goods/<slug>/`` page, scoped strictly to the main product block."""
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA}

    col_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProduct__col--content\b[^"\']*["\'][^>]*>', html, re.I)
    col_block = _extract_balanced_div(html, col_m.start()) if col_m else None
    product_ld, category = _extract_jsonld_objects(html)
    if not col_block and not product_ld:
        return {"status": ParseStatus.EMPTY_CARD}

    col_open = col_m.group(0) if col_m else ""
    col_html = col_block or ""

    h1_m = re.search(r"<h1\b[^>]*>(.*?)</h1>", col_html, re.S | re.I)
    title = _clean_text(h1_m.group(1)) if h1_m else _ld_str(product_ld.get("name"))

    ld_url = R.flatten_text(product_ld.get("url"), "url", "@id") or ""
    ld_slug = extract_slug(ld_url) or ""
    requested_id = product_id_from_slug(slug)
    body_ids = _card_ids_from_markup(col_open, ld_url, ld_slug)
    if len(body_ids) > 1 or (requested_id and body_ids and requested_id not in body_ids):
        return {"status": ParseStatus.MISMATCHED_CARD}
    body_id = next(iter(body_ids), "")

    sku_text = R.flatten_text(product_ld.get("sku")) or ""
    resolved_slug = slug or ld_slug
    product_id = body_id or (sku_text if sku_text.isdigit() else "") or product_id_from_slug(resolved_slug)
    url = card_url(resolved_slug) if resolved_slug else page_link(ld_url, SITE_BASE, ALLOWED_HOSTS)

    brand_node = product_ld.get("brand")
    brand = _ld_str(brand_node.get("name") if isinstance(brand_node, dict) else brand_node)

    description = _ld_str(product_ld.get("description"))
    if len(description) > 1200:
        description = description[:1197].rstrip() + "..."

    props = _parse_additional_properties(product_ld.get("additionalProperty"))

    hp_m = re.search(r'<div\b[^>]*class=["\'][^"\']*\bProduct__headPrice\b[^"\']*["\'][^>]*>', col_html, re.I)
    hp_html = (_extract_balanced_div(col_html, hp_m.start()) or "") if hp_m else col_html
    log_price_name, is_green_attr = _extract_cart_price_attrs(col_html)
    prices = _extract_price_roles(hp_html, log_price_name=log_price_name, is_green_attr=is_green_attr)
    weight_text, weight_g, volume_ml, unit_price_rub, unit_price_unit, is_weighted = _extract_card_weight_and_unit(
        col_html, col_open, title, props["weight_prop"], prices
    )

    offers = product_ld.get("offers")
    avail_uri = (R.flatten_text(offers.get("availability")) or "") if isinstance(offers, dict) else ""
    in_stock, availability = _stock_from_schema(avail_uri)
    stock_conflict = False
    if in_stock is not False and ("CartButton__content--add" in col_html or "Product__availability" in col_html):
        cart = _MainCartStock(product_id)
        cart.feed(col_html)
        if cart.unavailable:
            stock_conflict = in_stock is True
            in_stock, availability = False, "Нет в наличии"
        elif in_stock is None and cart.available:
            in_stock, availability = True, "В наличии"
    elif in_stock is None and col_html:
        # Preserve the legacy fallback only on cards without cart controls.
        low_col = col_html.lower()
        if any(tok in low_col for tok in _OUT_OF_STOCK):
            in_stock, availability = False, "Нет в наличии"
        elif "в корзину" in low_col:
            in_stock, availability = True, "В наличии"

    if in_stock is False:
        _clear_oos_prices(prices)
        unit_price_rub = None
        unit_price_unit = ""

    agg = product_ld.get("aggregateRating")
    rating = R.coerce_rating(agg.get("ratingValue")) if isinstance(agg, dict) else None
    review_count = R.coerce_int(agg.get("reviewCount")) if isinstance(agg, dict) else None

    image = _image_url(R.flatten_text(product_ld.get("image"), "url", "contentUrl") or "")

    return {
        "status": ParseStatus.OK,
        "product_id": product_id,
        "slug": resolved_slug,
        "title": title,
        "brand": brand,
        "category": category,
        "description": description,
        "price_rub": prices["price_rub"],
        "wholesale_price_rub": prices["wholesale_price_rub"],
        "wholesale_condition": prices["wholesale_condition"],
        "card_price_rub": prices["card_price_rub"],
        "old_price_rub": prices["old_price_rub"],
        "price_unit": prices["price_unit"],
        "unit_price_rub": unit_price_rub,
        "unit_price_unit": unit_price_unit,
        "weight_text": weight_text,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "is_weighted": is_weighted,
        "promo_notice": prices["promo_notice"],
        "in_stock": in_stock,
        "availability": availability,
        "stock_conflict": stock_conflict,
        "rating": rating,
        "review_count": review_count,
        "composition": props["composition"],
        "shelf_life": props["shelf_life"],
        "storage_conditions": props["storage_conditions"],
        "kcal_100g": props["kcal_100g"],
        "proteins_100g": props["proteins_100g"],
        "fats_100g": props["fats_100g"],
        "carbs_100g": props["carbs_100g"],
        "url": url,
        "image": image,
        "price_text": prices["price_text"],
        "wholesale_price_text": prices["wholesale_price_text"],
        "card_price_text": prices["card_price_text"],
        "old_price_text": prices["old_price_text"],
    }


# END_BLOCK_CARD_PARSER
