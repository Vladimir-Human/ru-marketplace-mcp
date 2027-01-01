"""Pure JSON parser and normalizer for Magnit (magnit.ru) webgate v2 responses.

No network, no asyncio, no FastMCP — pure offline functions tested directly
against trimmed real captures from ``magnit.ru/webgate/v2/``.

Grocery data-truth invariants enforced here (verified live 2026-12-04):
  1. **Loyalty-card separation («По карте»):** Magnit's badge ``id="3"`` /
     ``text="По карте"`` explicitly states *"Скидка действует только для участников
     программы лояльности... Ищите в магазинах ценники «Цена по карте»"*. When
     this badge is present, upstream ``price`` (in integer kopecks) is placed in
     ``card_price_rub`` with ``price_kind="loyalty_card"``, and everyday
     ``price_rub`` stays ``None`` — ``promotion.oldPrice`` is never promoted into
     ``price_rub``.
  2. **Zero / missing / out-of-stock prices:** always ``None``, never ``0``.
  3. **Weighted produce:** ``weighted.isWeighted=true`` keeps ``unit`` equal to
     ``weighted.shelfLabel`` (e.g. ``"800г"``), ``weight_g`` equal to
     an undisputed whole-gram ``weighted.shelfWeight`` or ``None``,
     regular per-unit rate in ``unit_price_rub``,
     conditional «По карте» per-unit rate in ``card_unit_price_rub``, and
     ``unit_price_label`` (e.g. ``"1кг"``) so an 800g shelf step is never
     disguised as a 1 kg price and a loyalty rate never leaks into regular
     ``unit_price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse Magnit webgate v2 search and card JSON into normalized dicts with grocery price/weight truth.
# SCOPE: Host/ID/store-code validation, challenge detection, kopeck-to-RUB coercion, loyalty/weight/unit parsing.
# DEPENDS: stdlib decimal,math,re,typing; mcp_core.kit, mcp_core.resilience, mcp_core.text_norm.
# LINKS: M-MAGNIT; M-MAGNIT-PARSER; M-RESILIENCE; M-KIT; R-NO-FABRICATION; R-INPUT-TRUST; R-OUTPUT-PAGE-URLS.
#        R-MAGNIT-CONNECTOR.weighted.
# KEYWORDS: shelf step, table weight, fractional grams.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_product_id: Validate a numeric Magnit goods ID or host-checked magnit.ru /product/<id> URL.
# validate_store_code: Strictly validate a numeric Magnit storeCode before putting it in a URL path.
# canonical_product_url: Build and host-check https://magnit.ru/product/<id>(-<seo_code>).
# normalize_image_url: Accept only allowlisted HTTPS Magnit media URLs.
# looks_like_challenge: Detect ServicePipe or WAF HTML challenge shells on non-JSON replies.
# _shelf_step_g: Keep only explicit whole grams that agree with the reported shelf mass.
# parse_search: Keep the observed storeCode separate from the request fallback (R-GROCERY-LOCATION.evidence).
# _parse_details_blocks: Preserve label conflicts without certifying incomplete exclusions (R-GROCERY-ADVISOR.exclusions).
# parse_card: Parse GET /webgate/v2/goods/{id}/stores/{storeCode} JSON into card detail and warnings.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any

from mcp_core import resilience as R
from mcp_core.kit import host_checked_id, page_link, url_on_hosts
from mcp_core.text_norm import normalize_text

SITE_BASE = "https://magnit.ru"
ALLOWED_HOSTS: tuple[str, ...] = ("magnit.ru", "www.magnit.ru")
IMAGE_HOSTS: tuple[str, ...] = ("images-foodtech.magnit.ru", "magnit.ru", "www.magnit.ru", ".magnit.ru")

_BARE_ID_RE = re.compile(r"^\d{6,12}$")
_PATH_ID_RE = re.compile(r"^/product/(\d{6,12})(?:-[A-Za-z0-9_%\-]+)?/?$")
_SEO_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,180}$")
_STORE_CODE_RE = re.compile(r"^\d{3,10}$")

# Single unambiguous package weight/volume token (e.g. "720г", "1.4кг", "930мл", "1.4л").
_MASS_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(кг|г|гр)(?![А-Яа-яA-Za-z])", re.IGNORECASE)
_VOL_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(мл|л)(?![А-Яа-яA-Za-z])", re.IGNORECASE)

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "servicepipe.tech/loaders",
    "/exhkqyad",
    "/xpvnsulc/",
    "__qrator",
    "ddos-guard",
    "cf-browser-verification",
    "smartcaptcha",
)

_LOYALTY_BADGE_IDS: frozenset[str] = frozenset({"3"})
_LOYALTY_BADGE_TEXTS: frozenset[str] = frozenset({"по карте", "цена по карте"})


# START_BLOCK_VALIDATION_AND_URLS


def extract_product_id(raw: str) -> str | None:
    """Extract and validate a positive numeric Magnit product ID from bare digits or a magnit.ru URL."""
    pid = host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_PATH_ID_RE, bare_re=_BARE_ID_RE)
    if not pid or set(pid) == {"0"}:
        return None
    return pid


def validate_store_code(raw: str) -> str | None:
    """Validate a numeric Magnit store code (3..10 digits, not all zeros)."""
    cleaned = (raw or "").strip()
    if not _STORE_CODE_RE.fullmatch(cleaned) or set(cleaned) == {"0"}:
        return None
    return cleaned


def canonical_product_url(product_id: str, seo_code: Any = "") -> str:
    """Build a host-checked canonical magnit.ru product page URL."""
    slug = str(seo_code).strip() if isinstance(seo_code, str) else ""
    path = f"/product/{product_id}-{slug}" if slug and _SEO_CODE_RE.fullmatch(slug) else f"/product/{product_id}"
    return page_link(path, SITE_BASE, ALLOWED_HOSTS)


def normalize_image_url(raw: Any) -> str:
    """Keep only allowlisted HTTPS Magnit product image URLs."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or "\\" in value or ".." in value:
        return ""
    if value.startswith("https://") and url_on_hosts(value, IMAGE_HOSTS):
        return value
    return ""


def looks_like_challenge(text: str) -> bool:
    """True when an upstream payload is a ServicePipe/WAF HTML challenge page rather than JSON."""
    sample = (text or "").lstrip()
    if not sample or sample.startswith("{") or sample.startswith("["):
        return False
    low = sample[:4096].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


# END_BLOCK_VALIDATION_AND_URLS
# START_BLOCK_NORMALIZATION_HELPERS


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _scalar_id_str(raw: Any) -> str:
    """Return stripped text for scalar str/int identifiers; never stringify dicts, lists, or bools."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _parse_kopecks(raw: Any) -> float | None:
    """Convert positive integer/numeric kopecks into roubles via coerce_price; <=0 or invalid -> None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return None
        return R.coerce_price(round(float(raw) / 100.0, 2))
    coerced = R.coerce_int(raw)
    if coerced is None or coerced <= 0:
        return None
    return R.coerce_price(round(coerced / 100.0, 2))


def _extract_badges(raw_badges: Any) -> tuple[list[str], bool]:
    """Return ``(badge_texts, is_loyalty_card_only)`` from upstream ``badges`` array."""
    texts: list[str] = []
    loyalty = False
    for entry in _as_list(raw_badges):
        if not isinstance(entry, dict):
            continue
        text = R.flatten_text(entry.get("text")) or ""
        if text and text not in texts:
            texts.append(text)
        badge_id = _scalar_id_str(entry.get("id"))
        if badge_id in _LOYALTY_BADGE_IDS or text.strip().lower() in _LOYALTY_BADGE_TEXTS:
            loyalty = True
    return texts, loyalty


def _extract_measure_from_title(title: str) -> tuple[int | None, int | None]:
    """Extract unambiguous single-pack ``(weight_g, volume_ml)`` from a product title."""
    mass_matches = _MASS_RE.findall(title)
    vol_matches = _VOL_RE.findall(title)
    weight_g: int | None = None
    volume_ml: int | None = None

    if len(mass_matches) == 1:
        num_str, unit = mass_matches[0]
        try:
            val = float(num_str.replace(",", "."))
            if math.isfinite(val) and val > 0:
                grams = round(val * 1000.0) if unit.lower() == "кг" else round(val)
                if 1 <= grams <= 100_000:
                    weight_g = grams
        except ValueError:
            pass

    if len(vol_matches) == 1:
        num_str, unit = vol_matches[0]
        try:
            val = float(num_str.replace(",", "."))
            if math.isfinite(val) and val > 0:
                ml = round(val * 1000.0) if unit.lower() == "л" else round(val)
                if 1 <= ml <= 100_000:
                    volume_ml = ml
        except ValueError:
            pass

    return weight_g, volume_ml


def _parse_rating(raw: Any) -> tuple[float | None, int | None, int | None]:
    """Return ``(rating, rating_count, review_count)`` with zero ratings mapped to None."""
    node = _as_dict(raw)
    rating = R.coerce_rating(node.get("rating"))
    if rating is not None and rating <= 0:
        rating = None
    scores = R.coerce_int(node.get("scoresCount"))
    if scores is not None and scores < 0:
        scores = None
    comments = R.coerce_int(node.get("commentsCount"))
    if comments is not None and comments < 0:
        comments = None
    return rating, scores, comments


def _parse_stock(raw_item: dict[str, Any]) -> tuple[bool | None, int | None]:
    """Derive ``(in_stock, quantity)`` from ``isMissing`` and ``quantity``."""
    is_missing = raw_item.get("isMissing")
    quantity = R.coerce_int(raw_item.get("quantity"))
    if quantity is not None and quantity < 0:
        quantity = None
    if is_missing is True:
        return False, quantity
    if quantity is not None:
        return quantity > 0, quantity
    if is_missing is False:
        return True, None
    return None, None


def _shelf_step_g(raw: object, label: str) -> int | None:
    """A label can contradict a native step, but cannot supply one. Never truncate fractional grams."""
    if isinstance(raw, float) and not raw.is_integer():
        return None
    if isinstance(raw, str) and not re.fullmatch(r"\d+(?:\s+\d{3})*", raw.strip()):
        return None
    grams = R.coerce_int(raw)
    if grams is None or grams <= 0:
        return None
    mass_label = normalize_text(label).casefold().replace("kg", "кг").replace("g", "г")
    mass_label = re.sub(r"(?<=\d)\s+(?=\d{3}(?!\d))", "", mass_label)  # Read 1 500 г as a single mass, not 500 г.
    for amount, unit in _MASS_RE.findall(mass_label):
        expected = Decimal(grams) / 1000 if unit == "кг" else grams
        if Decimal(amount.replace(",", ".")) != expected:
            return None
    return grams


def _parse_pricing_and_weight(
    raw_item: dict[str, Any],
    *,
    title: str,
    in_stock: bool | None,
    is_loyalty_card: bool,
) -> dict[str, Any]:
    """Resolve regular vs loyalty-card prices, struck old price, and weighted/unit metadata."""
    promo = _as_dict(raw_item.get("promotion"))
    weighted = _as_dict(raw_item.get("weighted"))
    is_weighted = bool(weighted.get("isWeighted") is True)

    if in_stock is False:
        old_price_rub: float | None = None
        discount_percent: int | None = None
        raw_price: float | None = None
        raw_unit_price: float | None = None
    else:
        old_price_rub = _parse_kopecks(promo.get("oldPrice"))
        raw_disc = R.coerce_int(promo.get("discountPercent"))
        discount_percent = raw_disc if (raw_disc is not None and 1 <= raw_disc <= 99) else None
        raw_price = _parse_kopecks(raw_item.get("price"))
        raw_unit_price = _parse_kopecks(weighted.get("unitPrice")) if is_weighted else None

    if raw_price is None:
        price_rub: float | None = None
        card_price_rub: float | None = None
        price_kind = ""
    elif is_loyalty_card:
        # Conditional 'По карте' price MUST NEVER populate everyday price_rub.
        price_rub = None
        card_price_rub = raw_price
        price_kind = "loyalty_card"
    else:
        price_rub = raw_price
        card_price_rub = None
        price_kind = "regular"

    if raw_unit_price is None:
        unit_price_rub: float | None = None
        card_unit_price_rub: float | None = None
    elif is_loyalty_card:
        # Conditional 'По карте' per-unit rate MUST NEVER leak into regular unit_price_rub.
        unit_price_rub = None
        card_unit_price_rub = raw_unit_price
    else:
        unit_price_rub = raw_unit_price
        card_unit_price_rub = None

    if is_weighted:
        unit = R.flatten_text(weighted.get("shelfLabel")) or "вес"
        weight_g = _shelf_step_g(weighted.get("shelfWeight"), unit)
        volume_ml = None
        unit_price_label = R.flatten_text(weighted.get("unitLabel")) or ""
    else:
        unit = "шт"
        weight_g, volume_ml = _extract_measure_from_title(title)
        unit_price_label = ""

    return {
        "price_rub": price_rub,
        "card_price_rub": card_price_rub,
        "price_kind": price_kind,
        "old_price_rub": old_price_rub,
        "discount_percent": discount_percent,
        "is_weighted": is_weighted,
        "unit": unit,
        "weight_g": weight_g,
        "volume_ml": volume_ml,
        "unit_price_rub": unit_price_rub,
        "card_unit_price_rub": card_unit_price_rub,
        "unit_price_label": unit_price_label,
    }


def _first_image(raw_gallery: Any) -> str:
    for entry in _as_list(raw_gallery):
        if isinstance(entry, dict):
            url = normalize_image_url(entry.get("url"))
            if url:
                return url
    return ""


# END_BLOCK_NORMALIZATION_HELPERS
# START_BLOCK_PUBLIC_PARSERS


def parse_search(payload: Any, *, store_code: str) -> dict[str, Any]:
    """Parse ``POST /webgate/v2/goods/search`` JSON into normalized item dicts and pagination."""
    if not isinstance(payload, dict):
        raise ValueError("magnit search payload is not a JSON object")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("magnit search payload lacks an 'items' list")
    pagination = _as_dict(payload.get("pagination"))

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        raw_id = raw.get("id") if raw.get("id") is not None else raw.get("productId")
        pid = extract_product_id(_scalar_id_str(raw_id)) or ""
        title = R.flatten_text(raw.get("name")) or ""
        raw_seo = raw.get("seoCode")
        seo_code = raw_seo.strip() if isinstance(raw_seo, str) else ""
        badges, is_loyalty = _extract_badges(raw.get("badges"))
        in_stock, quantity = _parse_stock(raw)
        pricing = _parse_pricing_and_weight(
            raw,
            title=title,
            in_stock=in_stock,
            is_loyalty_card=is_loyalty,
        )
        rating, rating_count, review_count = _parse_rating(raw.get("ratings"))
        item_store = validate_store_code(_scalar_id_str(raw.get("storeCode")))
        items.append(
            {
                "product_id": pid,
                "seo_code": seo_code,
                "title": title,
                **pricing,
                "in_stock": in_stock,
                "quantity": quantity,
                "rating": rating,
                "rating_count": rating_count,
                "review_count": review_count,
                "badges": badges,
                "store_code": item_store or store_code,
                "quoted_store_code": item_store,
                "url": canonical_product_url(pid, seo_code) if pid else "",
                "image": _first_image(raw.get("gallery")),
            }
        )

    total = R.coerce_int(pagination.get("totalCount"))
    has_more = bool(pagination.get("hasMore") is True)
    next_offset = R.coerce_int(pagination.get("nextOffset")) if has_more else None
    corrected_term = R.flatten_text(payload.get("correctedTerm")) or ""
    return {
        "items": items,
        "total": total,
        "has_more": has_more,
        "next_offset": next_offset,
        "corrected_term": corrected_term,
        "warnings": [],
    }


_COMPOSITION_LIMIT = 1000
_CHARACTERISTICS_LIMIT = 25
_TRACE_FREE = "не содержит следов"
# Only known group titles are structural. An unfamiliar group can itself be an
# empty warning, even if the block uses a table rather than a string value.
_DETAIL_GROUPS = {
    "tableType": {"", "характеристики", "условия хранения"},
    "nutritionFactsType": {"", "пищевая ценность в 100 граммах"},
    "fsaCertificateType": {"", "документы"},
}


def _label_name(name: str) -> str:
    # Match the spelling seen by the advisor, including whitespace and a trailing colon.
    return " ".join(normalize_text(name).casefold().replace("ё", "е").split()).removesuffix(":").rstrip()


def _join_declarations(previous: str, value: str) -> str:
    """Keep distinct risk statements in separate clauses, within the composition display budget."""
    if len(previous) >= _COMPOSITION_LIMIT:
        return previous[:_COMPOSITION_LIMIT]
    prefix = previous + "; " if previous else ""
    return (prefix + value[:_COMPOSITION_LIMIT])[:_COMPOSITION_LIMIT]


def _parse_details_blocks(raw_details: Any) -> dict[str, Any]:
    """Extract description, composition, nutrition_per_100g, brand, manufacturer, characteristics, and kg weight."""
    description = ""
    composition = ""
    brand = ""
    manufacturer = ""
    weight_from_table_g: int | None = None
    nutrition: dict[str, str] = {}
    characteristics: dict[str, str] = {}
    incomplete = False

    def record_label(name: str, value: object) -> None:
        nonlocal incomplete
        # flatten_text selects a single element from a list/object. A partial declaration
        # cannot support a negative claim, even beside a separate, complete composition.
        if not name or not isinstance(value, str) or not (text := value.strip()):
            incomplete = True
            return
        if len(text) > _COMPOSITION_LIMIT:
            incomplete = True
            text = text[:_COMPOSITION_LIMIT]
        previous = characteristics.get(name)
        if previous is None:
            if len(characteristics) >= _CHARACTERISTICS_LIMIT:
                incomplete = True
                return
            characteristics[name] = text
        elif previous != text:
            incomplete = True
            # Keep named risks visible to the veto. Never union different trace-free lists.
            if _label_name(name) != _TRACE_FREE:
                characteristics[name] = _join_declarations(previous, text)

    for block in _as_list(raw_details):
        if not isinstance(block, dict):
            continue
        bname = (R.flatten_text(block.get("name")) or "").strip()
        raw_btype = block.get("type")
        btype = raw_btype.strip() if isinstance(raw_btype, str) else ""
        bval = (R.flatten_text(block.get("value")) or "").strip()
        label = _label_name(bname)

        if label == "описание":
            if bval and not description:
                description = bval[:1500]
        elif label == "состав":
            if not isinstance(block.get("value"), str) or not bval:
                incomplete = True
            elif composition != bval:
                if composition or len(bval) > _COMPOSITION_LIMIT:
                    incomplete = True
                composition = _join_declarations(composition, bval)
        elif "value" in block or label not in _DETAIL_GROUPS.get(btype, set()):
            # The advisor, not the parser, interprets unfamiliar standalone declarations.
            # Do not promote a standalone negative into a new source of clearance.
            if label == _TRACE_FREE:
                incomplete = True
            else:
                record_label(bname, block.get("value"))

        if btype == "nutritionFactsType":
            for p in _as_list(block.get("parameters")):
                if not isinstance(p, dict):
                    continue
                pn = R.flatten_text(p.get("name")) or ""
                pv = R.flatten_text(p.get("value")) or ""
                if pn and pv:
                    nutrition[pn] = pv
        elif btype == "tableType":
            for p in _as_list(block.get("parameters")):
                if not isinstance(p, dict):
                    continue
                pn = R.flatten_text(p.get("name")) or ""
                # Never use last-wins or flatten a potential declaration, even if its
                # heading does not use the usual words for traces or allergens.
                low_pn = pn.lower()
                if low_pn not in {"бренд", "производитель", "вес, кг"}:
                    record_label(pn, p.get("value"))
                    continue
                pv = R.flatten_text(p.get("value")) or ""
                if not pn or not pv:
                    continue
                if len(characteristics) < _CHARACTERISTICS_LIMIT:
                    characteristics[pn] = pv
                if low_pn == "бренд" and not brand:
                    brand = pv
                elif low_pn == "производитель" and not manufacturer:
                    manufacturer = pv
                elif low_pn == "вес, кг" and weight_from_table_g is None:
                    try:
                        kg = float(pv.replace(",", "."))
                        if math.isfinite(kg) and 0 < kg <= 100:
                            weight_from_table_g = round(kg * 1000.0)
                    except ValueError:
                        pass

    # The public card is a bounded mapping, not a multimap. Once evidence is lost or
    # disputed, no spelling of the negative field may survive as independent clearance.
    if incomplete:
        characteristics = {k: v for k, v in characteristics.items() if _label_name(k) != _TRACE_FREE}

    return {
        "description": description,
        "composition": composition,
        "incomplete_labels": incomplete,
        "brand": brand,
        "manufacturer": manufacturer,
        "weight_from_table_g": weight_from_table_g,
        "nutrition_per_100g": nutrition,
        "characteristics": characteristics,
    }


def parse_card(payload: Any, *, product_id: str, store_code: str) -> tuple[dict[str, Any], list[str]]:
    """Parse ``GET /webgate/v2/goods/{id}/stores/{storeCode}`` JSON into normalized card dict and warnings."""
    if not isinstance(payload, dict):
        raise ValueError("magnit card payload is not a JSON object")
    raw_id = payload.get("id")
    upstream_pid = extract_product_id(_scalar_id_str(raw_id))
    if upstream_pid != product_id:
        raise ValueError(f"magnit card upstream id {raw_id!r} does not match requested product_id {product_id!r}")
    pid = upstream_pid
    title = R.flatten_text(payload.get("name")) or ""
    if not title:
        raise ValueError("magnit card payload lacks product name")

    raw_seo = payload.get("seoCode")
    seo_code = raw_seo.strip() if isinstance(raw_seo, str) else ""
    badges, is_loyalty = _extract_badges(payload.get("badges"))
    in_stock, quantity = _parse_stock(payload)
    pricing = _parse_pricing_and_weight(
        payload,
        title=title,
        in_stock=in_stock,
        is_loyalty_card=is_loyalty,
    )
    details = _parse_details_blocks(payload.get("details"))
    # A product specification can describe a fixed pack, not the quantity priced on a weighed shelf.
    if not pricing["is_weighted"] and pricing["weight_g"] is None:
        pricing["weight_g"] = details["weight_from_table_g"]

    rating, rating_count, review_count = _parse_rating(payload.get("ratings"))
    pickup_only = payload.get("pickupOnly") if isinstance(payload.get("pickupOnly"), bool) else None
    item_store = validate_store_code(_scalar_id_str(payload.get("storeCode")))

    warnings: list[str] = []
    if details["incomplete_labels"]:
        warnings.append("info:incomplete_labels: Magnit ingredient or allergen labels are incomplete or conflicting")
    if in_stock is False:
        warnings.append("info:out_of_stock: item is currently unavailable at this Magnit store (prices set to None)")
    elif pricing["price_kind"] == "loyalty_card":
        warnings.append(
            "info:loyalty_card_only: Magnit quotes only a conditional 'По карте' (Карта Магнит Плюс) "
            "price for this item (price_rub=None; see card_price_rub)"
        )
    elif pricing["price_rub"] is None and pricing["card_price_rub"] is None:
        warnings.append("no_price: Magnit card returned no usable positive price")

    card = {
        "product_id": pid,
        "seo_code": seo_code,
        "title": title,
        "brand": details["brand"],
        "manufacturer": details["manufacturer"],
        "description": details["description"],
        "composition": details["composition"],
        **pricing,
        "in_stock": in_stock,
        "quantity": quantity,
        "pickup_only": pickup_only,
        "rating": rating,
        "rating_count": rating_count,
        "review_count": review_count,
        "badges": badges,
        "nutrition_per_100g": details["nutrition_per_100g"],
        "characteristics": details["characteristics"],
        "store_code": item_store or store_code,
        "quoted_store_code": item_store,
        "url": canonical_product_url(pid, seo_code),
        "image": _first_image(payload.get("gallery")),
    }
    return card, warnings


# END_BLOCK_PUBLIC_PARSERS
