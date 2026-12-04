"""Pure HTML parsing and validation logic for Maxidom (www.maxidom.ru).

Zero network calls, zero I/O, zero async code. Maxidom serves Bitrix SSR HTML
carrying ``<article itemscope itemtype="http://schema.org/Product" class="l-product ...">``
tiles on search pages and ``var tgConfig`` + specs tables on product cards.

Critical HTML trap verified live on 2026-12-04: Maxidom leaves commented-out template
prices inside live price divs (e.g. ``<!--17 290<sup>99</sup>--> 3 550<span>₽/шт.</span>``)
and hidden ``0 ₽`` / ``-0%`` discount placeholders. Comments MUST be stripped before price
extraction and hidden/d-none nodes MUST be ignored.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure URL/code validation, comment-safe HTML parsing, DIY unit extraction, and SmartCaptcha wall detection for Maxidom.
# SCOPE: Pure deterministic parsing only; no httpx, asyncio, FastMCP, or filesystem I/O.
# DEPENDS: mcp_core.kit (page_link); mcp_core.resilience; stdlib html, json, re, urllib.parse, typing.
# LINKS: M-MAXIDOM; M-KIT; M-RESILIENCE; R-MAXIDOM-CONNECTOR; R-NO-FABRICATION; R-INPUT-TRUST; R-NAV-HOSTS.invariant; R-OUTPUT-PAGE-URLS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SITE_BASE/PAGE_HOSTS/FETCH_HOSTS/IMAGE_HOSTS: Strict host allowlist constants for www.maxidom.ru.
# strict_page_url_path: Validate scheme, host, default port, dots, userinfo and control chars before extracting path.
# extract_code_and_path: Validate bare numeric Maxidom code or canonical /catalog/<section>/<code>/ URL.
# strip_html_comments: Remove <!-- ... --> comments cleanly in O(N) before extracting prices or units.
# parse_search_html: Parse Maxidom search HTML tiles, total count, and honest empty-search notices.
# parse_card_html: Parse Maxidom product card HTML with strict product_id verification.
# looks_like_challenge: Distinguish active SmartCaptcha/WAF walls from dormant preloaded SmartCaptcha scripts.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link

# START_BLOCK_CONSTANTS
SITE_BASE = "https://www.maxidom.ru"
PAGE_HOSTS: tuple[str, ...] = ("www.maxidom.ru", "maxidom.ru")
FETCH_HOSTS: tuple[str, ...] = ("www.maxidom.ru",)
IMAGE_HOSTS: tuple[str, ...] = ("www.maxidom.ru", "maxidom.ru")

_BARE_CODE_RE = re.compile(r"^[1-9]\d{5,11}$")
_PRODUCT_PATH_RE = re.compile(r"^/catalog/[a-z0-9][a-z0-9_-]{1,180}/([1-9]\d{5,11})/?$", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PRODUCT_COUNT_RE = re.compile(r"var\s+productCount\s*=\s*['\"](\d+)['\"]")
_PRICE_NUM_UNIT_RE = re.compile(
    r"(\d{1,9}(?:[ \u00a0\u2009\u202f]\d{1,3}){0,4}(?:[.,]\d{1,2})?)\s*₽\s*/\s*([^\s<]+)",
    re.IGNORECASE,
)
_UNIT_SLASH_RE = re.compile(r"₽\s*/\s*([^\s<]+)", re.IGNORECASE)
_TG_CONFIG_RE = re.compile(r"var\s+tgConfig\s*=\s*(\{[^\n;]{10,4000}\})\s*;")
_VUE_BRAND_FIELD_RE = re.compile(r"'brand'\s*:\s*'([^']*)'")
_VUE_SKU_FIELD_RE = re.compile(r"'sku'\s*:\s*'([^']*)'")
_DATA_PRICE_RE = re.compile(r'data-repid_price="([^"]+)"')
_CARD_SCHEMA_AVAIL_RE = re.compile(
    r'itemprop="availability"[^>]{0,120}(?:href|content)="[^"]{0,120}/(InStock|OutOfStock|SoldOut|Discontinued|PreOrder)"',
    re.IGNORECASE,
)
_CARD_AVAIL_RE = re.compile(
    r"(В наличии:\s*[^<]{1,40}|В наличии|Товар недоступен к продаже|Нет в наличии|Под заказ)",
    re.IGNORECASE,
)
_CARD_IMG_SRC_RE = re.compile(r'src="(/upload/iblock/[^"]{1,260}\.(?:jpg|jpeg|png|webp))"', re.IGNORECASE)
_SUP_KOPECK_RE = re.compile(r"(\d)\s*<sup[^>]{0,60}>\s*(\d{2})\s*</sup>", re.IGNORECASE)
_SUP_SQ_RE = re.compile(r"<sup[^>]{0,60}>\s*2\s*</sup>", re.IGNORECASE)
_SUP_CU_RE = re.compile(r"<sup[^>]{0,60}>\s*3\s*</sup>", re.IGNORECASE)
_INVISIBLE_CHARS = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\ufeff"
    + "".join(chr(c) for c in range(0xFE00, 0xFE10))
)

_ACTIVE_CHALLENGE_MARKERS: tuple[str, ...] = (
    "/showcaptcha",
    "checkbox_captcha",
    "smartcaptcha-container",
    "вы не робот",
    "ddos-guard",
    "/__qrator/",
    "доступ ограничен",
    "/xpvnsulc/",
)
_OOS_PATTERNS = ("нет в наличии", "недоступен", "снят с продажи", "под заказ", "закончил")
_MAX_SPECS = 80
# END_BLOCK_CONSTANTS


# START_BLOCK_INPUT_AND_HELPERS
def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _INVISIBLE_CHARS for ch in value)


def strict_page_url_path(raw: str, allowed_hosts: tuple[str, ...]) -> str | None:
    """Validate scheme, host, default port, dots, userinfo and control chars before returning path."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        return None
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text) or "\\" in text or ".." in text or "%2e" in text.lower():
        return None
    if text.startswith("/"):
        if text.startswith("//"):
            return None
        try:
            return urllib.parse.urlsplit(text).path
        except ValueError:
            return None
    candidate = text if "://" in text else (f"https://{text}" if "//" not in text else text)
    try:
        parts = urllib.parse.urlsplit(candidate)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if ":" in parts.netloc and port is None:
        return None
    if (parts.scheme == "https" and port not in (None, 443)) or (parts.scheme == "http" and port not in (None, 80)):
        return None
    raw_host = parts.netloc.split(":", 1)[0]
    if not raw_host or raw_host.startswith(".") or raw_host.endswith(".") or ".." in raw_host:
        return None
    if raw_host.lower() not in {h.lower() for h in allowed_hosts}:
        return None
    return parts.path


def extract_code_and_path(code_or_url: str) -> tuple[str | None, str | None]:
    """Return ``(code, verified_relative_path)`` from bare numeric code or strict maxidom.ru URL."""
    if not isinstance(code_or_url, str) or _has_control_chars(code_or_url):
        return None, None
    stripped = code_or_url.strip()
    if not stripped:
        return None, None
    if _BARE_CODE_RE.fullmatch(stripped):
        return stripped, None
    path = strict_page_url_path(stripped, PAGE_HOSTS)
    if not path:
        return None, None
    match = _PRODUCT_PATH_RE.fullmatch(path)
    if not match:
        return None, None
    norm_path = path if path.endswith("/") else f"{path}/"
    return match.group(1), norm_path


def strip_html_comments(text: str) -> str:
    """Linear-time O(N) HTML comment removal (immune to unclosed-comment ReDoS)."""
    if "<!--" not in text:
        return text
    parts: list[str] = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end < 0:
            break
        pos = end + 3
    return "".join(parts)


def clean_html(value: str) -> str:
    if not value:
        return ""
    stripped = _HTML_TAG_RE.sub(" ", value)
    return _WS_RE.sub(" ", html_lib.unescape(stripped)).strip()


def _normalize_sup_markup(raw: str) -> str:
    """Preserve Maxidom ``<sup>`` fractional kopecks (``1 290<sup>99</sup>``) and area/volume units (``м<sup>2</sup>``)."""
    if "<sup" not in raw.lower():
        return raw
    text = _SUP_KOPECK_RE.sub(r"\1.\2", raw)
    text = _SUP_SQ_RE.sub("²", text)
    return _SUP_CU_RE.sub("³", text)


def _normalize_unit(raw: str) -> str:
    unit = clean_html(_normalize_sup_markup(raw)).strip().lstrip("/").strip()
    low = unit.lower()
    if low in {"м2", "m2", "м 2"}:
        return "м²"
    if low in {"м3", "m3", "м 3"}:
        return "м³"
    return unit


def _iter_articles(html_text: str) -> list[str]:
    """Extract all ``<article ... class="l-product..." ...>...</article>`` blocks in O(N)."""
    out: list[str] = []
    pos = 0
    while True:
        start = html_text.find("<article", pos)
        if start < 0:
            break
        tag_end = html_text.find(">", start)
        if tag_end < 0:
            break
        end = html_text.find("</article>", tag_end)
        if end < 0:
            break
        header = html_text[start:tag_end]
        if "l-product" in header:
            out.append(html_text[start : end + len("</article>")])
        pos = end + len("</article>")
    return out


# END_BLOCK_INPUT_AND_HELPERS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def _parse_availability_text(text: str) -> bool | None:
    low = text.strip().lower()
    if not low:
        return None
    if any(marker in low for marker in _OOS_PATTERNS):
        return False
    if "в наличии" in low:
        return True
    return None


def _parse_price_div(block: str, cls_prefix: str) -> tuple[str, str]:
    """Return ``(full_class_attr, inner_html)`` for the first div carrying ``cls_prefix`` in O(N)."""
    low = block.lower()
    needle = cls_prefix.lower()
    pos = 0
    while True:
        idx = low.find(needle, pos)
        if idx < 0:
            return "", ""
        div_start = low.rfind("<div", max(0, idx - 300), idx)
        if div_start < 0:
            pos = idx + len(needle)
            continue
        tag_end = block.find(">", idx)
        if tag_end < 0:
            return "", ""
        open_tag = block[div_start:tag_end]
        c_idx = open_tag.lower().find('class="')
        if c_idx < 0:
            pos = tag_end + 1
            continue
        c_end = open_tag.find('"', c_idx + 7)
        if c_end < 0:
            pos = tag_end + 1
            continue
        cls_attr = open_tag[c_idx + 7 : c_end]
        if needle not in cls_attr.lower():
            pos = tag_end + 1
            continue
        depth = 1
        scan = tag_end + 1
        n = len(low)
        while depth > 0:
            nxt_close = low.find("</div>", scan)
            if nxt_close < 0:
                return "", ""
            nxt_open = low.find("<div", scan, nxt_close)
            if nxt_open >= 0:
                after = nxt_open + 4
                if after < n and low[after] in (" ", "\t", "\n", "\r", ">", "/"):
                    gt = block.find(">", after, nxt_close)
                    if gt >= 0:
                        depth += 1
                        scan = gt + 1
                        continue
                scan = after
                continue
            depth -= 1
            if depth == 0:
                return cls_attr, block[tag_end + 1 : nxt_close]
            scan = nxt_close + 6
        return "", ""


def _find_tag_inner_linear(html_text: str, open_prefix: str, close_tag: str, max_inner: int = 2_000) -> str:
    """Extract inner HTML of the first tag starting with ``open_prefix`` in O(N)."""
    low = html_text.lower()
    idx = low.find(open_prefix.lower())
    if idx < 0:
        return ""
    gt = html_text.find(">", idx)
    if gt < 0:
        return ""
    end = low.find(close_tag.lower(), gt + 1, gt + 1 + max_inner)
    if end < 0:
        return ""
    return html_text[gt + 1 : end]


def _find_class_inner_linear(html_text: str, cls_token: str, close_tag: str, max_inner: int = 1_000) -> str:
    """Extract inner HTML of the first element whose class attribute contains ``cls_token`` in O(N)."""
    low = html_text.lower()
    idx = low.find(cls_token.lower())
    if idx < 0:
        return ""
    gt = html_text.find(">", idx)
    if gt < 0:
        return ""
    end = low.find(close_tag.lower(), gt + 1, gt + 1 + max_inner)
    if end < 0:
        return ""
    return html_text[gt + 1 : end]


def _extract_card_chars_linear(html_text: str) -> list[tuple[str, str]]:
    """Extract ``(label, value)`` pairs from Maxidom card specs in strict O(N) time."""
    out: list[tuple[str, str]] = []
    name_marker = 'flypage__product-essence-character-name"'
    data_marker = 'flypage__product-essence-character-data"'
    low = html_text.lower()
    pos = 0
    while True:
        nm = low.find(name_marker, pos)
        if nm < 0:
            break
        nm_gt = html_text.find(">", nm + len(name_marker))
        if nm_gt < 0:
            break
        nm_end = low.find("</span>", nm_gt + 1, nm_gt + 600)
        if nm_end < 0:
            pos = nm_gt + 1
            continue
        search_end = min(len(html_text), nm_end + 800)
        dm = low.find(data_marker, nm_end + 7, search_end)
        if dm < 0:
            pos = nm_end + 7
            continue
        dm_gt = html_text.find(">", dm + len(data_marker))
        if dm_gt < 0:
            pos = dm + len(data_marker)
            continue
        dm_end = low.find("</span>", dm_gt + 1, dm_gt + 1_200)
        if dm_end < 0:
            pos = dm_gt + 1
            continue
        lbl = clean_html(html_text[nm_gt + 1 : nm_end])
        val = clean_html(html_text[dm_gt + 1 : dm_end])
        if lbl and val:
            out.append((lbl, val))
        pos = dm_end + 7
    return out


def _extract_brief_specs_linear(article: str) -> list[dict[str, str]]:
    """Extract ``<li>Label: <span>Value</span></li>`` pairs in O(N) without dotall regex."""
    out: list[dict[str, str]] = []
    low = article.lower()
    pos = 0
    while True:
        li = low.find("<li>", pos)
        if li < 0:
            break
        li_end = low.find("</li>", li + 4, li + 600)
        if li_end < 0:
            pos = li + 4
            continue
        chunk = article[li + 4 : li_end]
        sp = chunk.lower().find("<span>")
        sp_end = chunk.lower().find("</span>", sp + 6) if sp >= 0 else -1
        if sp > 0 and sp_end > sp:
            lbl = clean_html(chunk[:sp]).rstrip(":").strip()
            val = clean_html(chunk[sp + 6 : sp_end])
            if lbl and val and ":" in chunk[:sp]:
                out.append({"label": lbl, "value": val})
        pos = li_end + 5
    return out


def _scalar_id(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ""


def _vue_impression_slice(html_text: str) -> str:
    idx = html_text.find("var vueImpression")
    if idx < 0:
        return ""
    end = html_text.find(";", idx, idx + 2_500)
    return html_text[idx : (end if end > idx else idx + 2_500)]


def _parse_article_tile(raw_article: str) -> dict[str, Any]:
    article = strip_html_comments(raw_article)

    href_m = re.search(r'<a[^>]*itemprop="url"[^>]*href="([^"]+)"', article, re.IGNORECASE)
    if not href_m:
        href_m = re.search(r'href="(/catalog/[a-z0-9_-]+/[1-9]\d{5,11}/)"', article, re.IGNORECASE)
    raw_href = href_m.group(1) if href_m else ""
    url = page_link(raw_href, SITE_BASE, PAGE_HOSTS)

    code = ""
    if raw_href:
        cm = _PRODUCT_PATH_RE.fullmatch(raw_href)
        if cm:
            code = cm.group(1)
    if not code:
        code_m = re.search(r"Код:\s*(?:&nbsp;|\s)*<span>(\d{6,12})</span>", article, re.IGNORECASE)
        if code_m:
            code = code_m.group(1)

    name_inner = _find_class_inner_linear(article, 'itemprop="name"', "</span>", max_inner=600)
    title = clean_html(name_inner)

    avail_cls, avail_inner = _parse_price_div(article, "lvl1__product-body-line-info-available")
    _ = avail_cls
    avail_text = clean_html(avail_inner)
    in_stock = _parse_availability_text(avail_text)

    # Price + selling unit from .l-product__price-base
    _base_cls, base_inner = _parse_price_div(article, "l-product__price-base")
    base_text = clean_html(_normalize_sup_markup(base_inner))
    price_unit = ""
    price_rub: float | None = None
    if in_stock is not False:
        pm = _PRICE_NUM_UNIT_RE.search(base_text)
        if pm:
            price_rub = R.coerce_price(pm.group(1))
            price_unit = _normalize_unit(pm.group(2))
        else:
            price_rub = R.coerce_price(base_text)
            if price_rub is None:
                ip_m = re.search(r'itemprop="price"[^>]*>([^<]+)<', article, re.IGNORECASE)
                if ip_m:
                    price_rub = R.coerce_price(ip_m.group(1))
            um = _UNIT_SLASH_RE.search(base_text)
            if um:
                price_unit = _normalize_unit(um.group(1))

    # Struck-through old price (ONLY when not hidden!)
    old_cls, old_inner = _parse_price_div(article, "l-product__price-discount-old")
    old_price: float | None = None
    if (
        in_stock is not False
        and price_rub is not None
        and "hidden" not in old_cls.lower()
        and "d-none" not in old_cls.lower()
    ):
        cand = R.coerce_price(clean_html(_normalize_sup_markup(old_inner)))
        if cand is not None and cand > price_rub:
            old_price = cand

    discount_pct: int | None = None
    if price_rub is not None and old_price is not None and old_price > price_rub:
        pct = round((1.0 - price_rub / old_price) * 100)
        discount_pct = pct if pct > 0 else None

    # Optional visible per-m2 / metre secondary price (ignore d-none!)
    metre_cls, metre_inner = _parse_price_div(article, "l-product__price-metre")
    sec_price: float | None = None
    sec_unit = ""
    if (
        in_stock is not False
        and metre_inner
        and "d-none" not in metre_cls.lower()
        and "hidden" not in metre_cls.lower()
    ):
        m_text = clean_html(_normalize_sup_markup(metre_inner))
        mm = _PRICE_NUM_UNIT_RE.search(m_text)
        if mm:
            sec_price = R.coerce_price(mm.group(1))
            sec_unit = _normalize_unit(mm.group(2))

    # Optional separate club/card price (never mixed into price_rub)
    club_cls, club_inner = _parse_price_div(article, "l-product__price-card")
    club_price: float | None = None
    if in_stock is not False and club_inner and "hidden" not in club_cls.lower() and "d-none" not in club_cls.lower():
        club_price = R.coerce_price(clean_html(_normalize_sup_markup(club_inner)))
        if price_rub is not None and club_price is not None and club_price >= price_rub:
            club_price = None

    brief_specs = _extract_brief_specs_linear(article)

    img_url = ""
    img_m = re.search(r'<img[^>]*class="l-product__photo[^"]*"[^>]*src="([^"]+)"', article, re.IGNORECASE)
    if img_m and "nophoto" not in img_m.group(1).lower():
        img_url = page_link(img_m.group(1), SITE_BASE, IMAGE_HOSTS)

    return {
        "product_id": code,
        "title": title,
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": discount_pct,
        "secondary_price_rub": sec_price,
        "secondary_price_unit": sec_unit,
        "club_price_rub": club_price,
        "in_stock": in_stock,
        "availability_text": avail_text,
        "brief_specs": brief_specs,
        "url": url,
        "image": img_url,
    }


def parse_search_html(html_text: str) -> dict[str, Any]:
    """Parse Maxidom ``/search/catalog/`` HTML into normalized listings and total count."""
    articles = _iter_articles(html_text)
    cnt_m = _PRODUCT_COUNT_RE.search(html_text)
    total = int(cnt_m.group(1)) if cnt_m else None

    if not articles:
        if total is not None and total > 0:
            return {"items": [], "total_available": total}
        low = html_text.lower()
        is_empty = (
            (total == 0)
            or ("ничего не найдено" in low)
            or ("товаров не найдено" in low)
            or ("по запросу" in low and "результаты поиска" in low)
        )
        if is_empty:
            return {"items": [], "total_available": 0}
        raise ValueError("Maxidom search HTML yielded zero product tiles and no empty-search marker")

    items = [_parse_article_tile(raw) for raw in articles]
    if total is None:
        total = len(items)
    return {"items": items, "total_available": total}


def strip_template_tags(html_text: str) -> str:
    """Strip unrendered Vue ``<template>...</template>`` blocks in O(N) without regex backtracking."""
    out: list[str] = []
    low = html_text.lower()
    pos = 0
    length = len(html_text)
    depth = 0
    while pos < length:
        if depth == 0:
            nxt = low.find("<template", pos)
            if nxt < 0:
                out.append(html_text[pos:])
                break
            after = nxt + 9
            if after < length and html_text[after] not in (" ", "\t", "\n", "\r", ">", "/"):
                out.append(html_text[pos:after])
                pos = after
                continue
            out.append(html_text[pos:nxt])
            gt = html_text.find(">", after)
            if gt < 0:
                break
            depth = 1
            pos = gt + 1
        else:
            nxt_open = low.find("<template", pos)
            nxt_close = low.find("</template>", pos)
            if nxt_close < 0:
                break
            if 0 <= nxt_open < nxt_close:
                after = nxt_open + 9
                if after < length and html_text[after] in (" ", "\t", "\n", "\r", ">", "/"):
                    gt = html_text.find(">", after)
                    if gt < 0:
                        break
                    depth += 1
                    pos = gt + 1
                    continue
                pos = after
                continue
            depth -= 1
            pos = nxt_close + 11
    return "".join(out)


def parse_card_html(html_text: str, *, requested_code: str, canonical_url: str) -> dict[str, Any]:
    """Parse Maxidom product card HTML and strictly verify returned product code."""
    clean = strip_html_comments(html_text)
    tg: dict[str, Any] = {}
    tg_m = _TG_CONFIG_RE.search(clean)
    if tg_m:
        try:
            parsed_tg = json.loads(tg_m.group(1))
            if isinstance(parsed_tg, dict):
                tg = parsed_tg
        except json.JSONDecodeError:
            tg = {}

    specs: list[dict[str, str]] = []
    spec_code = ""
    mpn = ""
    for lbl, val in _extract_card_chars_linear(clean):
        if len(specs) < _MAX_SPECS:
            specs.append({"label": lbl, "value": val})
        low_lbl = lbl.lower()
        if low_lbl == "код товара":
            spec_code = val
        elif low_lbl == "артикул" and not mpn:
            mpn = val

    returned_code = _scalar_id(tg.get("product_id")) or spec_code
    if not returned_code:
        raise ValueError("Maxidom card HTML missing product_id / Код товара")
    if returned_code != requested_code:
        raise ValueError(f"returned product code {returned_code!r} does not match requested {requested_code!r}")

    h1_inner = _find_tag_inner_linear(clean, "<h1", "</h1>", max_inner=1_000)
    tg_name = R.flatten_text(tg.get("product_name")) or ""
    title = clean_html(h1_inner) if h1_inner else clean_html(tg_name)
    if not title:
        raise ValueError(f"Maxidom card {requested_code} missing title")

    vue_slice = _vue_impression_slice(clean)
    brand_m = _VUE_BRAND_FIELD_RE.search(vue_slice) if vue_slice else None
    brand = clean_html(brand_m.group(1)) if brand_m else ""
    if not mpn and vue_slice:
        sku_m = _VUE_SKU_FIELD_RE.search(vue_slice)
        if sku_m:
            mpn = clean_html(sku_m.group(1))
    category = clean_html(R.flatten_text(tg.get("product_category_name")) or "")

    rendered = strip_template_tags(clean)
    howmuch_inner = _find_class_inner_linear(
        rendered, "flypage__product-essence-available-adress-howmuch", "</div>", max_inner=300
    )
    schema_m = _CARD_SCHEMA_AVAIL_RE.search(rendered)
    avail_m = _CARD_AVAIL_RE.search(rendered)

    avail_text = ""
    in_stock: bool | None = None
    if howmuch_inner:
        avail_text = clean_html(howmuch_inner)
        in_stock = _parse_availability_text(avail_text)
    if in_stock is None and avail_m:
        avail_text = clean_html(avail_m.group(1))
        in_stock = _parse_availability_text(avail_text)
    if in_stock is None and schema_m:
        schema_val = schema_m.group(1).lower()
        if schema_val == "instock":
            in_stock = True
            avail_text = avail_text or "В наличии"
        elif schema_val in {"outofstock", "soldout", "discontinued"}:
            in_stock = False
            avail_text = avail_text or "Нет в наличии"
        elif schema_val == "preorder":
            in_stock = False
            avail_text = avail_text or "Под заказ"

    dp_m = _DATA_PRICE_RE.search(clean)
    raw_price: Any = (
        tg.get("product_price") if tg.get("product_price") is not None else (dp_m.group(1) if dp_m else None)
    )
    if in_stock is None and raw_price in (0, "0", None) and "недоступен" in rendered.lower():
        in_stock = False

    price_rub: float | None = None
    old_price: float | None = None
    discount_pct: int | None = None
    price_unit = ""
    meas_inner = _find_class_inner_linear(clean, "lvl1__product-body-buy-price-measure", "</span>", max_inner=120)
    if meas_inner:
        meas_norm = clean_html(_normalize_sup_markup(meas_inner))
        um = _UNIT_SLASH_RE.search(meas_norm)
        price_unit = _normalize_unit(um.group(1)) if um else _normalize_unit(meas_norm)

    if in_stock is not False:
        price_rub = R.coerce_price(raw_price)
        orig_cand = R.coerce_price(tg.get("product_originalPrice"))
        if price_rub is not None and orig_cand is not None and orig_cand > price_rub:
            old_price = orig_cand
            pct = round((1.0 - price_rub / old_price) * 100)
            discount_pct = pct if pct > 0 else None

    img_m = _CARD_IMG_SRC_RE.search(clean)
    image = page_link(img_m.group(1), SITE_BASE, IMAGE_HOSTS) if img_m else ""

    return {
        "product_id": returned_code,
        "mpn": mpn,
        "title": title,
        "brand": brand,
        "category": category,
        "price_rub": price_rub,
        "price_unit": price_unit,
        "old_price_rub": old_price,
        "discount_percent": discount_pct,
        "secondary_price_rub": None,
        "secondary_price_unit": "",
        "club_price_rub": None,
        "in_stock": in_stock,
        "availability_text": avail_text,
        "specs": specs,
        "url": page_link(canonical_url, SITE_BASE, PAGE_HOSTS),
        "image": image,
    }


def looks_like_challenge(body: str) -> bool:
    """Detect active SmartCaptcha/WAF walls without false-flagging dormant SmartCaptcha scripts on healthy pages."""
    if not body:
        return False
    # Healthy Maxidom pages preload Yandex SmartCaptcha script alongside real catalog markup.
    if any(ok in body for ok in ('class="l-product', "var tgConfig", "var productCount", "flypage__product")):
        return False
    low = body[:20_000].lower()
    return any(marker in low for marker in _ACTIVE_CHALLENGE_MARKERS)


# END_BLOCK_SEARCH_AND_CARD_PARSERS
