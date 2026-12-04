"""Pure Uteka (uteka.ru) Nuxt 3 SSR payload parser and input validator.

Every function here is pure: no network, no asyncio, no FastMCP, no disk I/O.
Uteka is a Russian pharmacy price aggregator. To preserve honest aggregator
semantics:
  - Search rows ALWAYS report ``min_price_rub`` / ``max_price_rub`` /
    ``avg_price_rub`` and keep ``price_rub=None`` so an aggregator "от X ₽"
    minimum is never disguised as a guaranteed single-pharmacy offer.
  - On product cards, ``partner_offers`` preserves each chain's ``min_price_rub``,
    ``pharmacy_count`` and ``has_other_prices``, setting ``price_rub`` ONLY when
    ``has_other_prices=False`` and ``pharmacy_count == 1``.
  - Catalog facts only — clinical leaflets and medical disease tags are ignored.
"""
# START_MODULE_CONTRACT
# PURPOSE: Decode Uteka Nuxt 3 __NUXT_DATA__ SSR payloads, parse search/card pharmacy facts, and validate inputs.
# SCOPE: Pure offline parsing, bounded devalue decoding, wall detection, and host-checked product URL/ID validation.
# DEPENDS: mcp_core.kit, mcp_core.resilience; uteka_connector.models_output; stdlib collections.abc,json,math,re,typing,urllib.parse.
# LINKS: M-UTEKA-PARSER; M-UTEKA; M-KIT; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_product_input: Validate positive Uteka product id or host-checked /product/<slug>-<id>/ URL.
# looks_like_wall_html: Distinguish DDoS-Guard/captcha challenge pages from real Nuxt SSR markup.
# decode_nuxt_devalue: Bounded, cycle-safe decoder for Nuxt 3 flat devalue JSON arrays.
# extract_nuxt_payload: Locate, parse and decode the __NUXT_DATA__ script tag from HTML.
# parse_search_html: Parse Uteka search HTML into honest aggregator search rows and totals.
# parse_card_html: Parse Uteka product card HTML and partner pharmacy chain quotes.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import page_link, url_on_hosts

from uteka_connector.models_output import (
    UtekaCardResponse,
    UtekaPartnerOfferOut,
    UtekaSearchItemOut,
)

SITE_BASE = "https://uteka.ru"
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("uteka.ru", "www.uteka.ru")

_POSITIVE_ID_RE = re.compile(r"^[1-9]\d{0,12}$")
_PRODUCT_ID_PATH_RE = re.compile(r"^/product/([1-9]\d{0,12})/?$", re.IGNORECASE)
_PRODUCT_SLUG_PATH_RE = re.compile(r"^/product/([a-z0-9][a-z0-9._-]{0,160}-[1-9]\d{0,12})/?$", re.IGNORECASE)
_NUXT_OPEN_RE = re.compile(r'<script\b[^>]*\bid=["\']__NUXT_DATA__["\'][^>]*>', re.IGNORECASE)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.IGNORECASE)

_WALL_MARKERS: tuple[str, ...] = (
    "ddos-guard",
    "checking your browser",
    "проверка браузера",
    "доступ ограничен",
    "access denied",
    "smartcaptcha",
    "captcha",
)

_DEVALUE_WRAPPERS: frozenset[str] = frozenset(
    {"ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef"}
)
_MAX_DEVALUE_DEPTH = 48
_MAX_DEVALUE_NODES = 120_000


# START_BLOCK_INPUT_VALIDATION
def parse_product_input(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS,
) -> tuple[str, str] | None:
    """Validate a positive Uteka product id or host-checked ``/product/...`` URL.

    Returns ``("id", digits)``, ``("slug", "<alias>-<digits>")``, or ``None``.
    """
    text = (raw or "").strip()
    if (
        not text
        or "\\" in text
        or ".." in text
        or "%2e" in text.lower()
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)
    ):
        return None
    if _POSITIVE_ID_RE.fullmatch(text):
        return ("id", text)
    if not url_on_hosts(text, allowed_hosts, allow_schemeless=True):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        if not parts.scheme and "//" not in text:
            parts = urllib.parse.urlsplit("https://" + text)
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if "\\" in parts.path or ".." in parts.path:
        return None
    id_match = _PRODUCT_ID_PATH_RE.fullmatch(parts.path)
    if id_match:
        return ("id", id_match.group(1))
    slug_match = _PRODUCT_SLUG_PATH_RE.fullmatch(parts.path)
    if slug_match:
        return ("slug", slug_match.group(1).lower())
    return None


def _find_nuxt_json_text(html: str) -> str | None:
    text = html or ""
    open_m = _NUXT_OPEN_RE.search(text)
    if not open_m:
        return None
    close_m = _SCRIPT_CLOSE_RE.search(text, open_m.end())
    if not close_m:
        return None
    return text[open_m.end() : close_m.start()]


def looks_like_wall_html(body: str) -> bool:
    """Return True when HTML lacks __NUXT_DATA__ and carries anti-bot wall text."""
    if _find_nuxt_json_text(body) is not None:
        return False
    head = body.lstrip()[:4000].lower()
    return any(marker in head for marker in _WALL_MARKERS)


# END_BLOCK_INPUT_VALIDATION


# START_BLOCK_NUXT_DEVALUE
# START_CONTRACT: decode_nuxt_devalue
# PURPOSE: Safely decode a Nuxt 3 flat devalue JSON array into Python objects.
# INPUTS: Parsed JSON list from <script id="__NUXT_DATA__">.
# OUTPUTS: Decoded root object (typically a dict).
# SIDE_EFFECTS: None; raises ValueError on malformed, out-of-range, overly deep, or oversized payloads.
# END_CONTRACT: decode_nuxt_devalue
def _is_ref_idx(value: Any) -> bool:
    """Return True only for genuine non-bool integer devalue table references."""
    return isinstance(value, int) and not isinstance(value, bool)


def decode_nuxt_devalue(raw_list: Any) -> Any:
    """Decode Nuxt 3 devalue array safely with cycle, depth and node-count guards."""
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError("Uteka __NUXT_DATA__ payload is not a non-empty JSON array")
    size = len(raw_list)
    cache: dict[int, Any] = {}
    visits = 0

    def resolve(idx: int, depth: int) -> Any:
        nonlocal visits
        if depth > _MAX_DEVALUE_DEPTH:
            raise ValueError("Uteka __NUXT_DATA__ exceeded maximum nesting depth")
        if _is_ref_idx(idx):
            if idx in {-1, -2, -3, -4, -5}:
                return None
            if idx == -6:
                return 0.0
        if not _is_ref_idx(idx) or not (0 <= idx < size):
            raise ValueError(f"Uteka __NUXT_DATA__ index out of range: {idx!r}")
        if idx in cache:
            return cache[idx]
        visits += 1
        if visits > _MAX_DEVALUE_NODES:
            raise ValueError("Uteka __NUXT_DATA__ exceeded node budget")

        val = raw_list[idx]
        if isinstance(val, list):
            if len(val) >= 2 and isinstance(val[0], str) and val[0] in _DEVALUE_WRAPPERS:
                res = resolve(val[1], depth + 1) if _is_ref_idx(val[1]) else val[1]
                cache[idx] = res
                return res
            if len(val) == 2 and val[0] == "Set" and isinstance(val[1], list):
                res_set = [resolve(item, depth + 1) if _is_ref_idx(item) else item for item in val[1]]
                cache[idx] = res_set
                return res_set
            if len(val) == 2 and val[0] == "Date":
                cache[idx] = val[1]
                return val[1]
            if len(val) == 1 and val[0] in {"null", "undefined"}:
                cache[idx] = None
                return None
            out_list: list[Any] = []
            cache[idx] = out_list
            for item in val:
                out_list.append(resolve(item, depth + 1) if _is_ref_idx(item) else item)
            return out_list
        if isinstance(val, dict):
            out_dict: dict[str, Any] = {}
            cache[idx] = out_dict
            for key, ref in val.items():
                out_dict[str(key)] = resolve(ref, depth + 1) if _is_ref_idx(ref) else ref
            return out_dict
        cache[idx] = val
        return val

    return resolve(0, 0)


def extract_nuxt_payload(html: str) -> dict[str, Any]:
    """Extract and decode the Nuxt 3 ``__NUXT_DATA__`` JSON script from HTML."""
    raw_json = _find_nuxt_json_text(html)
    if raw_json is None:
        raise ValueError("Uteka HTML is missing the __NUXT_DATA__ script block")
    try:
        raw_arr = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Uteka __NUXT_DATA__ is not valid JSON ({exc.msg})") from exc
    decoded = decode_nuxt_devalue(raw_arr)
    if not isinstance(decoded, dict):
        raise ValueError("Uteka __NUXT_DATA__ root did not decode to an object")
    return decoded


# END_BLOCK_NUXT_DEVALUE


# START_BLOCK_FIELD_HELPERS
def _https_url_or_none(raw: Any) -> str | None:
    text = R.flatten_text(raw)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme == "https" and bool(parts.hostname) else None


def _positive_rating(raw: Any, *, review_count: int | None = None) -> float | None:
    if review_count is not None and review_count <= 0:
        return None
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
    else:
        s = str(raw).strip().replace(",", ".")
        if not s or len(s) > 40:
            return None
        try:
            val = float(s)
        except (ValueError, OverflowError):
            return None
    if not math.isfinite(val) or val <= 0:
        return None
    return R.coerce_rating(round(val, 2))


def _prescription_flag(raw: Mapping[str, Any]) -> bool | None:
    for key in ("isPrescriptionDrug", "hasRecipe"):
        val = raw.get(key)
        if isinstance(val, bool):
            return val
    return None


def _first_image(raw: Mapping[str, Any]) -> str | None:
    imgs = raw.get("images")
    if isinstance(imgs, list):
        for entry in imgs:
            url = _https_url_or_none(entry)
            if url:
                return url
    return None


def _canonical_url(
    alias: str | None, pid: int, hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
) -> tuple[str, str | None]:
    clean_alias = (alias or "").strip().strip("/")
    slug = f"{clean_alias}-{pid}" if clean_alias else str(pid)
    return slug, page_link(f"/product/{slug}/", SITE_BASE, hosts) or None


def _extract_range_prices(
    raw: Mapping[str, Any],
    *,
    is_available: bool | None,
) -> tuple[float | None, float | None, float | None, float | None, int | None]:
    if is_available is False:
        return None, None, None, None, None
    min_p = R.coerce_price(raw.get("minPrice"))
    max_p = R.coerce_price(raw.get("maxPrice"))
    avg_p = R.coerce_price(raw.get("avgPrice"))
    if max_p is not None and min_p is not None and max_p < min_p:
        max_p = None
    old_p = R.coerce_price(raw.get("oldPrice"))
    if old_p is not None and (min_p is None or old_p <= min_p):
        old_p = None
    disc = R.coerce_int(raw.get("discountPercent"))
    if disc is not None and not (1 <= disc <= 99):
        disc = None
    return min_p, max_p, avg_p, old_p, disc


# END_BLOCK_FIELD_HELPERS


# START_BLOCK_SEARCH_AND_CARD_PARSERS
def _parse_search_product(raw: Mapping[str, Any]) -> UtekaSearchItemOut | None:
    pid = R.coerce_int(raw.get("productId"))
    if pid is None or pid <= 0:
        return None
    title = R.flatten_text(raw.get("fullTitle") or raw.get("title"))
    if not title:
        return None
    is_avail = raw.get("isAvailable") if isinstance(raw.get("isAvailable"), bool) else None
    min_p, max_p, avg_p, old_p, disc = _extract_range_prices(raw, is_available=is_avail)
    slug, url = _canonical_url(R.flatten_text(raw.get("alias")), pid)
    review_count = R.coerce_int(raw.get("reviewCount"))
    return UtekaSearchItemOut(
        product_id=str(pid),
        slug=slug,
        title=title,
        dosage=R.flatten_text(raw.get("dose")),
        release_form=R.flatten_text(raw.get("dosage")),
        pack_count=R.coerce_int(raw.get("amount")),
        pack_text=R.flatten_text(raw.get("amountText")),
        active_substance=R.flatten_text(raw.get("activeSubstance")),
        manufacturer=R.flatten_text(raw.get("producer") or raw.get("fullProducer")),
        country=R.flatten_text(raw.get("country")),
        prescription_required=_prescription_flag(raw),
        price_rub=None,  # Multi-pharmacy aggregator search hit: NEVER disguise "от X ₽" min as concrete offer price.
        min_price_rub=min_p,
        max_price_rub=max_p,
        avg_price_rub=avg_p,
        old_price_rub=old_p,
        discount_percent=disc,
        pharmacy_count=R.coerce_int(raw.get("pharmacyCount")),
        pharmacy_pickup_count=R.coerce_int(raw.get("pharmacyPickupCount")),
        in_stock=is_avail,
        rating=_positive_rating(raw.get("reviewRating"), review_count=review_count),
        review_count=review_count,
        url=url,
        image_url=_first_image(raw),
    )


def parse_search_html(
    html: str,
) -> tuple[list[UtekaSearchItemOut], int | None, float | None, float | None, list[str]]:
    """Parse Uteka search page HTML into typed aggregator rows, totals and warnings."""
    decoded = extract_nuxt_payload(html)
    pinia = decoded.get("pinia")
    if not isinstance(pinia, Mapping):
        raise ValueError("Uteka __NUXT_DATA__ is missing 'pinia'")
    product_list = pinia.get("productList")
    if not isinstance(product_list, Mapping):
        raise ValueError("Uteka __NUXT_DATA__ is missing 'pinia.productList'")
    raw_products = product_list.get("products")
    if not isinstance(raw_products, list):
        raise ValueError("Uteka 'pinia.productList.products' is not a list")

    total = R.coerce_int(product_list.get("totalCount"))
    total_min = R.coerce_price(product_list.get("totalMinPrice"))
    total_max = R.coerce_price(product_list.get("totalMaxPrice"))
    items: list[UtekaSearchItemOut] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    for entry in raw_products:
        if not isinstance(entry, Mapping):
            warnings.append("search_item_skipped: non-object entry")
            continue
        item = _parse_search_product(entry)
        if item is None:
            warnings.append("search_item_skipped: missing productId or title")
            continue
        if item.product_id in seen_ids:
            continue
        seen_ids.add(item.product_id)
        items.append(item)

    return items, total, total_min, total_max, warnings


def _parse_partner_offer(raw: Mapping[str, Any]) -> UtekaPartnerOfferOut | None:
    partner = raw.get("partner")
    if not isinstance(partner, Mapping):
        return None
    chain = R.flatten_text(partner.get("title"))
    if not chain:
        return None
    pid = R.coerce_int(raw.get("partnerId") or partner.get("partnerId"))
    min_p = R.coerce_price(raw.get("minPrice"))
    has_other = raw.get("hasOtherPrices") if isinstance(raw.get("hasOtherPrices"), bool) else None
    pharm_count = R.coerce_int(raw.get("pharmacyCount"))
    concrete = min_p if (min_p is not None and has_other is False and pharm_count == 1) else None
    rating_obj = partner.get("rating")
    chain_rating = _positive_rating(rating_obj.get("totalRating")) if isinstance(rating_obj, Mapping) else None
    return UtekaPartnerOfferOut(
        partner_id=str(pid) if pid is not None else "",
        pharmacy_chain=chain,
        pharmacy_count=pharm_count,
        has_other_prices=has_other,
        min_price_rub=min_p,
        price_rub=concrete,
        rating=chain_rating,
    )


def parse_card_html(
    html: str, *, expected_id: str | None = None, offers_limit: int = 15
) -> tuple[UtekaCardResponse, list[str]]:
    """Parse Uteka product card HTML and partner-chain quotes into ``UtekaCardResponse``."""
    decoded = extract_nuxt_payload(html)
    data = decoded.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("Uteka card __NUXT_DATA__ is missing 'data'")

    product: Mapping[str, Any] | None = None
    raw_partners: list[Any] = []
    for key, val in data.items():
        if "page-data" in key and isinstance(val, Mapping):
            meta = val.get("meta")
            if isinstance(meta, Mapping) and isinstance(meta.get("product"), Mapping):
                product = meta["product"]
        elif "partner-prices" in key and isinstance(val, list):
            raw_partners = val

    if product is None:
        raise ValueError("Uteka card payload is missing page-data.meta.product")
    pid = R.coerce_int(product.get("productId"))
    title = R.flatten_text(product.get("fullTitle") or product.get("title"))
    if pid is None or pid <= 0 or not title:
        raise ValueError("Uteka card product is missing positive productId or title")
    if expected_id is not None and str(pid) != expected_id:
        raise ValueError(f"Uteka card productId mismatch: expected {expected_id}, got {pid}")

    warnings: list[str] = []
    is_avail = product.get("isAvailable") if isinstance(product.get("isAvailable"), bool) else None
    min_p, max_p, avg_p, old_p, disc = _extract_range_prices(product, is_available=is_avail)
    slug, url = _canonical_url(R.flatten_text(product.get("alias")), pid)
    review_count = R.coerce_int(product.get("reviewCount"))

    partner_offers: list[UtekaPartnerOfferOut] = []
    for entry in raw_partners:
        if isinstance(entry, Mapping):
            parsed = _parse_partner_offer(entry)
            if parsed is not None:
                partner_offers.append(parsed)
    partner_offers.sort(key=lambda o: (o.min_price_rub is None, o.min_price_rub or float("inf")))

    cheapest_chain = next((o.pharmacy_chain for o in partner_offers if o.min_price_rub is not None), None)
    concrete_offers = [o for o in partner_offers if o.price_rub is not None]
    concrete_offers.sort(key=lambda o: o.price_rub if o.price_rub is not None else float("inf"))
    cheapest_concrete = concrete_offers[0] if concrete_offers else None

    if min_p is None and cheapest_concrete is None and is_avail is not False:
        warnings.append("no_price: Uteka card returned no readable pharmacy price")

    card = UtekaCardResponse(
        status="success",
        product_id=str(pid),
        slug=slug,
        title=title,
        dosage=R.flatten_text(product.get("dose")),
        release_form=R.flatten_text(product.get("dosage")),
        pack_count=R.coerce_int(product.get("amount")),
        pack_text=R.flatten_text(product.get("amountText")),
        pack_type=R.flatten_text(product.get("pack1n")),
        active_substance=R.flatten_text(product.get("activeSubstance")),
        manufacturer=R.flatten_text(product.get("producer") or product.get("fullProducer")),
        country=R.flatten_text(product.get("country")),
        prescription_required=_prescription_flag(product),
        price_rub=cheapest_concrete.price_rub if (cheapest_concrete is not None and is_avail is not False) else None,
        concrete_offer_chain=(
            cheapest_concrete.pharmacy_chain if (cheapest_concrete is not None and is_avail is not False) else None
        ),
        min_price_rub=min_p,
        max_price_rub=max_p,
        avg_price_rub=avg_p,
        old_price_rub=old_p,
        discount_percent=disc,
        cheapest_chain=cheapest_chain,
        pharmacy_count=R.coerce_int(product.get("pharmacyCount")),
        pharmacy_pickup_count=R.coerce_int(product.get("pharmacyPickupCount")),
        in_stock=is_avail,
        rating=_positive_rating(product.get("reviewRating"), review_count=review_count),
        review_count=review_count,
        url=url,
        image_url=_first_image(product),
        partner_offers=partner_offers[: max(1, offers_limit)],
    )
    return card, warnings


# END_BLOCK_SEARCH_AND_CARD_PARSERS
