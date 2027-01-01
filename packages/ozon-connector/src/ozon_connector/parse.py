"""Pure Ozon composer widget and review normalization helpers.

No network, browser, environment or filesystem I/O lives here.
"""
# START_MODULE_CONTRACT
# PURPOSE: Normalize Ozon card widgets and collect review pages without fabricating prices or author PII.
# SCOPE: Pure JSON/dict transformations shared by ozon_connector.server.
# DEPENDS: M-OZON-SELLER; mcp_core.resilience; stdlib dataclasses,datetime,json,typing.
# LINKS: R-OZON-SELLER; M-OZON-PARSE; M-OZON; M-RESILIENCE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-OZON-REVIEW-ITEM-ID.
# KEYWORDS: pooled variants, first score, duplicate UUIDs, paging total.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _price_str_to_float: Parse an Ozon price string via shared R.coerce_price.
# _parse_widgets: Normalize card widget fields without inventing missing prices.
# _ts_to_iso: Convert unix-seconds timestamps to UTC ISO-8601 strings.
# _coerce_review_item_id: Normalize positive int or ASCII decimal-string review itemId to int.
# _parse_review_item: Normalize review text, score and variant item_id without author identity.
# _parse_review_page: Accumulate reviews and pool metadata in source order; return paging for the server.
# END_MODULE_MAP

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field
from typing import Any

from mcp_core import resilience as R

from ozon_connector.seller import card_seller


# START_BLOCK_WIDGET_AND_REVIEW_PARSERS
def _price_str_to_float(s: Any) -> float | None:
    """Parse an Ozon price string via shared R.coerce_price (returns None for <=0 or ambiguous ranges)."""
    return R.coerce_price(s)


def _parse_widgets(payload: dict) -> dict[str, Any]:
    widgets = payload.get("widgetStates") or {}
    out: dict[str, Any] = {}
    websale_price = False
    sellers: list[dict[str, Any]] = []

    for key, val in widgets.items():
        try:
            data = json.loads(val) if isinstance(val, str) else val
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue

        if "webPrice" in key:
            if isinstance(data.get("isAvailable"), bool):
                out["is_available"] = data["isAvailable"]
                if data["isAvailable"] is False and websale_price:
                    out.pop("price", None)
                    out.pop("price_original", None)
                    websale_price = False
            if ("price" not in out or websale_price) and (data.get("price") or data.get("cardPrice")):
                p = _price_str_to_float(data.get("price"))
                orig = _price_str_to_float(data.get("originalPrice"))
                out["price"], out["card_price"] = p, _price_str_to_float(data.get("cardPrice"))
                out["price_original"] = orig if (p is None or orig is None or orig > p) else None
                websale_price = False

        elif "webSale" in key:
            cti = data.get("cellTrackingInfo")
            tracking = cti.get("product") if isinstance(cti, dict) else {}
            if isinstance(tracking, dict) and tracking and "price" not in out and out.get("is_available") is not False:
                final, base = tracking.get("finalPrice"), tracking.get("price")
                cur = final if final is not None else base
                if cur is not None:
                    p, orig = R.coerce_price(cur), R.coerce_price(base)
                    out["price"] = p
                    out["price_original"] = orig if (p is None or orig is None or orig > p) else None
                    websale_price = True
                    offer = data.get("offer")
                    if "is_available" not in out:
                        out["is_available"] = offer.get("isAvailable") if isinstance(offer, dict) else None

        elif "webReviewProductScore" in key:
            out["rating_score"] = data.get("totalScore")
            out["rating_count"] = data.get("reviewsCount")

        elif "webStickyProducts" in key or "webProductHeading" in key:
            if "title" not in out and data.get("title"):
                out["title"] = data["title"]
            seller = data.get("seller") or {}
            if isinstance(seller, dict) and seller:
                sellers.append(seller)

        elif key.partition("-")[0] == "webCurrentSeller":
            # This is a UI cell, not a seller object. Its generic id, profile
            # slug and action URL do not establish the store's numeric ID.
            cell = data.get("sellerCell")
            if isinstance(cell, dict) and "sellerId" in cell:
                sellers.append({k: cell[k] for k in ("sellerId", "name", "link") if k in cell})

        elif "webShortCharacteristics" in key:
            chars = data.get("characteristics")
            # a dict-wrapper or non-list drift must not crash the slice
            out["characteristics"] = chars[:30] if isinstance(chars, list) else []

    if sellers:
        out["seller"] = card_seller(sellers)
    return out


def _ts_to_iso(ts: Any) -> str | None:
    """Convert a unix-seconds timestamp (int or numeric str) to UTC ISO-8601."""
    try:
        return datetime.datetime.fromtimestamp(int(ts), tz=datetime.UTC).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _coerce_review_item_id(value: Any) -> int | None:
    """Normalize an Ozon review itemId (positive int or ASCII decimal string) to int.

    Ozon's webListReviews serves 10-digit SKUs as decimal strings ("3157082368")
    as well as ints; booleans (bool is a subclass of int), non-positive values
    and malformed strings or containers return None (#214, R-OZON-REVIEW-ITEM-ID).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if s.isascii() and s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def _parse_review_item(r: dict) -> dict[str, Any]:
    """Map one raw Ozon review object to our compact shape.

    Text fields are coerced to str before slicing: a drifted rich-text wrapper
    (comment as {'text': ...}) must not crash the whole tool (audit 2026-06-01
    CONFIRMED: dict comment raised KeyError on [:1500])."""
    content = r.get("content")
    usefulness = r.get("usefulness")
    # nested objects may drift to non-dict (list/str/null); coerce so a single
    # drifted review can't crash the whole tool (audit wave-2 DRIFT).
    content = content if isinstance(content, dict) else {}
    usefulness = usefulness if isinstance(usefulness, dict) else {}

    def _text(v: object) -> str:
        if isinstance(v, str):
            return v
        if isinstance(v, dict):
            inner = v.get("text")
            if isinstance(inner, str):
                return inner
        return ""

    photos = content.get("photos")
    return {
        "score": content.get("score"),
        "text": _text(content.get("comment"))[:1500],
        "positive": _text(content.get("positive"))[:500],
        "negative": _text(content.get("negative"))[:500],
        "useful": usefulness.get("useful"),
        "photos": len(photos) if isinstance(photos, list) else 0,
        "date": _ts_to_iso(r.get("publishedAt") or r.get("createdAt")),
        # Ozon serves ONE review pool per card family, so a review here may well
        # describe a different variant — in practice often a different brand.
        # itemId is the only field that says which product it is actually about.
        "item_id": _coerce_review_item_id(r.get("itemId")),
    }


# END_BLOCK_WIDGET_AND_REVIEW_PARSERS


# START_BLOCK_REVIEW_PAGES


@dataclass(frozen=True)
class _ReviewBatch:
    collected: list[dict[str, Any]] = field(default_factory=list)
    pool_variants: dict[str, str] = field(default_factory=dict)
    seen_uuids: set[str] = field(default_factory=set)
    score_first: dict[str, Any] = field(default_factory=dict)
    total_from_paging: Any = None


# START_CONTRACT: _parse_review_page
# PURPOSE: Collect one page in source order, keeping the first occurrence of each usable UUID across pages.
# INPUTS: Validated widgets, the preceding batch and the requested review limit.
# OUTPUTS: Updated batch and this page's paging object for the server's continuation decision.
# SIDE_EFFECTS: None; only the new batch's containers are modified.
# END_CONTRACT: _parse_review_page
def _parse_review_page(
    widgets: dict[str, Any], previous: _ReviewBatch, limit: int
) -> tuple[_ReviewBatch, dict[str, Any]]:
    def _widget(widgets: dict, prefix: str) -> dict:
        for k, v in widgets.items():
            if k.startswith(prefix):
                try:
                    parsed = json.loads(v) if isinstance(v, str) else v
                except (json.JSONDecodeError, TypeError):
                    return {}
                # a drifted widget body (null/list/scalar) must yield {} so the
                # caller's .get() chain can't crash (audit wave-2 DRIFT).
                return parsed if isinstance(parsed, dict) else {}
        return {}

    collected = previous.collected.copy()
    pool_variants = previous.pool_variants.copy()
    seen_uuids = previous.seen_uuids.copy()
    score_first = previous.score_first
    total_from_paging = previous.total_from_paging
    if not score_first:
        score_first = _widget(widgets, "webReviewProductScore")

    list_w = _widget(widgets, "webListReviews")
    # products maps every SKU sharing this pool to its name, which is what
    # turns a foreign item_id into something a caller can act on.
    raw_products = list_w.get("products")
    if isinstance(raw_products, dict):
        for variant_sku, info in raw_products.items():
            if isinstance(info, dict) and isinstance(info.get("name"), str):
                pool_variants.setdefault(str(variant_sku), info["name"][:200])
    paging = list_w.get("paging")
    if not isinstance(paging, dict):
        paging = {}  # a non-dict paging drift must not crash the nested .get
    if total_from_paging is None:
        total_from_paging = paging.get("total")

    reviews_list = list_w.get("reviews")
    for r in reviews_list if isinstance(reviews_list, list) else []:
        if len(collected) >= limit:
            break
        if not isinstance(r, dict):
            continue
        raw_uuid = r.get("uuid")
        uuid = str(raw_uuid) if isinstance(raw_uuid, (str, int)) and not isinstance(raw_uuid, bool) else ""
        if uuid and uuid in seen_uuids:
            continue
        if uuid:
            seen_uuids.add(uuid)
        collected.append(_parse_review_item(r))

    batch = _ReviewBatch(
        collected=collected,
        pool_variants=pool_variants,
        seen_uuids=seen_uuids,
        score_first=score_first,
        total_from_paging=total_from_paging,
    )
    return batch, paging


# END_BLOCK_REVIEW_PAGES
