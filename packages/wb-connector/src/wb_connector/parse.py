"""Pure Wildberries parsing helpers: product flattening, prices, ids, menu nodes and basket hosts.

Moved verbatim out of server.py (move-only); server.py re-imports every name, so
``server._card_item_dict`` and the other helpers keep working for callers and tests.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pure parsing and routing helpers for the Wildberries tools (no network).
# SCOPE: Basket hosts, product flattening and prices, response shapes, API refusals, v9 outcomes, review dates, search ids, menu nodes.
# DEPENDS: fastmcp ToolError; mcp_core.resilience, mcp_core.errors, mcp_core.logging; models_output; settings; stdlib datetime,json,math,string,typing.
# LINKS: M-WB; R-WB-DOM-FALLBACK; R-EMPTY-NOT-SUCCESS; R-DRIFT; R-WB-BASKET-ROUTE; R-WB-ORIGINAL-PRICE-ROLE; R-WB-CARD-INTEGRITY; R-OUTPUT-PAGE-URLS.wb; packages/wb-connector/tests.
# KEYWORDS: HTML wall, cooldown, legacy fallback, empty page.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _basket_for_sku: Basket CDN host for an nm id.
# _card_item_dict: Flatten one WB product into the shared card-item shape.
# _checked_card_items: Keep requested identities and diagnose positive stock without a sellable price.
# _extract_price_rub: Separate current and basic prices, converting kopecks to rubles.
# _recover_search_ids: Numeric product ids from a search-goods response.
# _api_refusal_reason: Classify 401/403/498 or HTML edge-wall responses uniformly across API routes.
# _extract_v9_products: Accept only integral totals consistent with the page.
# _classify_v9_response: Distinguish a page (even empty) from refusal, rate limit, transport failure or drift.
# _menu_node/_find_menu_subtree: Bounded category nodes and breadth-first lookup.
# _category_page_url: A menu path as a full https://www.wildberries.ru link.
# END_MODULE_MAP

from __future__ import annotations

import datetime
import json
import math
import string
from typing import Any, Literal

from fastmcp.exceptions import ToolError
from mcp_core import resilience as R
from mcp_core.errors import ParserDriftError, raise_tool_error
from mcp_core.kit import page_link
from mcp_core.logging import log_event
from mcp_core.sources import BY_NAME

from wb_connector.models_output import WbCategoryNode
from wb_connector.settings import get_settings

# Inclusive upper vol bound (nm_id // 100000) per basket host. Source: WB's own
# origin route map (cdn.wbbasket.ru/api/v3/upstreams, mediabasket_route_map) as
# snapshotted on 2026-09-18 by the public wb-private-api package; WB's MediaBasket
# CTO confirms basket 28 = vol 5190-5501 (Habr, 2025-11-27). The table before
# 2026-11-17 ended at vol 4997 with wrong bounds for baskets 26-27, so every
# newer card (e.g. nm 1241789136, vol 12417 -> basket-44) went to the fallback
# host and read as not_found (audit cycle 1).
_BASKET_UPPER_VOLS: tuple[tuple[int, str], ...] = (
    (143, "01"),
    (287, "02"),
    (431, "03"),
    (719, "04"),
    (1007, "05"),
    (1061, "06"),
    (1115, "07"),
    (1169, "08"),
    (1313, "09"),
    (1601, "10"),
    (1655, "11"),
    (1919, "12"),
    (2045, "13"),
    (2189, "14"),
    (2405, "15"),
    (2621, "16"),
    (2837, "17"),
    (3053, "18"),
    (3269, "19"),
    (3485, "20"),
    (3701, "21"),
    (3917, "22"),
    (4133, "23"),
    (4349, "24"),
    (4565, "25"),
    (4877, "26"),
    (5189, "27"),
    (5501, "28"),
    (5813, "29"),
    (6125, "30"),
    (6437, "31"),
    (6749, "32"),
    (7061, "33"),
    (7373, "34"),
    (7685, "35"),
    (7997, "36"),
    (8309, "37"),
    (8741, "38"),
    (9173, "39"),
    (9605, "40"),
    (10373, "41"),
    (11141, "42"),
    (11909, "43"),
    (12677, "44"),
    (13445, "45"),
    (14213, "46"),
    (14981, "47"),
    (15749, "48"),
    (16517, "49"),
    (17285, "50"),
    (18053, "51"),
    (18821, "52"),
    (19589, "53"),
    (20357, "54"),
    (21125, "55"),
    (21893, "56"),
    (22661, "57"),
    (23429, "58"),
    (24197, "59"),
    (24965, "60"),
    (25733, "61"),
    (26501, "62"),
    (27269, "63"),
    (28037, "64"),
    (28805, "65"),
)


def _basket_for_sku(nm_id: int) -> str:
    """Basket CDN host for an nm id from WB's route map; the configured fallback above it."""
    vol = nm_id // 100000
    table = _BASKET_UPPER_VOLS
    for upper, nn in table:
        if vol <= upper:
            return f"basket-{nn}.wbbasket.ru"
    log_event("wb.basket_fallback_used", vol=vol, fallback=get_settings().basket_fallback)
    return f"{get_settings().basket_fallback}.wbbasket.ru"


def _decode_mojibake(s: object) -> str:
    """Fix WB double-encoded UTF-8. Best-effort: keeps correct strings alone.

    Accepts ANY type and returns a str: a drifted/null field (text=None, or a
    rich-text dict) must not crash the downstream [:1500] slice — this helper is
    the single chokepoint every WB text field flows through (audit wave-2 DRIFT:
    text/pros/cons=None raised 'NoneType not subscriptable')."""
    if not isinstance(s, str):
        return ""
    if not s:
        return s
    try:
        fixed = s.encode("latin-1").decode("utf-8")
        cyr_orig = sum("\u0400" <= c <= "\u04ff" for c in s)
        cyr_fixed = sum("\u0400" <= c <= "\u04ff" for c in fixed)
        return fixed if cyr_fixed > cyr_orig else s
    except (UnicodeDecodeError, UnicodeEncodeError):
        return s


def _single_product_color(value: Any) -> str:
    """Keep only unambiguous typed color evidence, never infer it from a title."""
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        return ""
    name = value[0].get("name")
    return _decode_mojibake(name).strip() if isinstance(name, str) else ""


def _card_item_dict(p: dict[str, Any]) -> dict[str, Any]:
    """Flatten one WB product object into the shared card-item shape.

    Used by wb_card, wb_search and wb_category_products so a product looks the
    same however it was found — a category walk and a text search stay directly
    comparable. Price extraction and the in_stock rule live in one place here,
    which matters because "in stock" means *both* a positive quantity and a real
    price: a quantity with no price is an unsellable listing, and calling it
    available would rank a dead item as the cheapest option.
    """
    cur_rub, orig_rub = _extract_price_rub(p)
    qty = R.coerce_int(p.get("totalQuantity"))
    return {
        "nm_id": p.get("id"),
        "name": _decode_mojibake(p.get("name", "")),
        "brand": _decode_mojibake(p.get("brand", "")),
        "color": _single_product_color(p.get("colors")),
        "supplier": _decode_mojibake(p.get("supplier", "")),
        "supplier_id": p.get("supplierId"),
        "supplier_rating": p.get("supplierRating"),
        "review_rating": p.get("reviewRating"),
        "feedbacks": p.get("feedbacks"),
        "total_quantity": qty,
        "in_stock": qty is not None and qty > 0 and cur_rub is not None,
        "price_rub": cur_rub,
        "price_original_rub": orig_rub,
    }


def _normalise_ws(value: object) -> str:
    """Collapse runs of whitespace into single spaces.

    Seller answers to buyer questions arrive with literal newlines and tabs in
    them (verified live Jul 2026). Left alone, a multi-line answer breaks any
    single-line rendering an agent produces, and a naive slice can end mid-escape.
    Accepts any type and always returns a str, matching ``_decode_mojibake``.
    """
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _extract_price_rub(p: dict) -> tuple[float | None, float | None]:
    """Return (current_rub, original_rub), or (None, None) if no live offer.

    WB v4 (pre-v1.0.0 (July 2026)): top-level priceU/salePriceU are null. Prices live in
    sizes[0].price.{product, basic} as integer kopecks.

    None (not 0.0) is returned when the SKU has no sellable price — verified
    pre-v1.0.0 (July 2026) that this coincides with totalQuantity==0 (out of stock). A 0.0
    sentinel would falsely rank a dead listing as the cheapest item, corrupting
    any "find the best/cheapest" comparison.
    """
    if not isinstance(p, dict):
        return (None, None)  # defensive: a non-dict product never has a price
    sizes = p.get("sizes") or []
    # A null / non-dict size entry must NOT crash the whole tool (audit
    # 2026-06-01 CONFIRMED: sizes:[None] raised AttributeError before attach_meta
    # could emit a drift warning). Find the first dict size with a dict price.
    if isinstance(sizes, list):
        for sz in sizes:
            if not isinstance(sz, dict):
                continue
            price = sz.get("price")
            if not isinstance(price, dict):
                continue
            # coerce so a number->string price drift ('12300') doesn't crash the
            # `/100` math (audit wave-2 round-2 DRIFT). coerce_price already
            # rejects <=0/junk and returns None.
            product = _kopeck_to_rub(price.get("product") or price.get("total"))
            if product:
                # A missing or refused basic amount is unknown, not "no discount" (P2-1 m2/m4).
                return (product, _kopeck_to_rub(price.get("basic")))
    sale = _kopeck_to_rub(p.get("salePriceU"))
    base = _kopeck_to_rub(p.get("priceU"))
    # Legacy priceU can stand alone, but salePriceU never proves an original price.
    return (sale or base, base)


def _kopeck_to_rub(v: object) -> float | None:
    """WB integer kopecks -> float rubles, tolerant of a number->string drift.
    Returns None for null/<=0/non-finite/unparseable (never crashes the /100
    math). json.loads admits Infinity by default and a huge int makes the
    division raise OverflowError, so a poisoned priceU cell degrades to
    no-price instead of corrupting a ranking or aborting the tool."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            rubles = v / 100
        except OverflowError:
            return None
        return rubles if rubles > 0 and math.isfinite(rubles) else None
    if isinstance(v, str):
        stripped = v.strip()
        if not stripped or any(c not in string.digits for c in stripped):
            return None
        try:
            amount = int(stripped)
        except ValueError:
            return None
        try:
            rubles = amount / 100
        except OverflowError:
            return None
        return rubles if rubles > 0 and math.isfinite(rubles) else None
    return None


def _expect_json_object(value: Any, label: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(obj, None)`` for a JSON object, else ``(None, error_dict)``.

    Exactly one element is ever non-None. Callers that raise on the error branch
    should pass the result through ``_require_object`` afterwards so the
    invariant is visible to type checkers instead of merely implied.
    """
    if isinstance(value, dict):
        return value, None
    return None, {
        "status": "error",
        "type": "parse",
        "message": f"{label} expected object, got {type(value).__name__}",
    }


def _require_object(obj: dict[str, Any] | None, label: str) -> dict[str, Any]:
    """Assert the non-error branch of ``_expect_json_object``.

    Reached only when the caller already handled the error tuple, so a None here
    means the two branches drifted apart in code — a bug, surfaced loudly as
    parser drift rather than an AttributeError three frames later.
    """
    if obj is None:
        raise_tool_error(ParserDriftError(f"{label}: expected an object", provider="wb"))
    return obj


def _card_products_checked(data: dict[str, Any]) -> tuple[list[Any], str | None]:
    if "products" in data:
        products = data.get("products")
        return (products, None) if isinstance(products, list) else ([], "products_not_list")
    nested = data.get("data")
    if isinstance(nested, dict):
        if "products" not in nested:
            return [], "products_missing"
        products = nested.get("products")
        return (products, None) if isinstance(products, list) else ([], "products_not_list")
    if "data" in data:
        return [], "data_not_object"
    return [], "products_missing"


def _card_products(data: dict[str, Any]) -> list[Any]:
    products, _error = _card_products_checked(data)
    return products


def _aggregate_offer_warnings(items: list[dict]) -> list[str]:
    """Roll per-item validation into connector-level warnings (systemic drift only)."""
    if not items:
        return ["no_items: zero parseable products returned"]
    from collections import Counter

    tally: Counter = Counter()
    for it in items:
        for w in R.validate_offer(it, require_title=True):
            tally[w.split(":")[0]] += 1
        # in_stock is a plain bool for wire-compatibility with 1.1.0, so a
        # missing totalQuantity collapses to False — indistinguishable from a
        # genuine sell-out. Count those separately: the caller can then read
        # total_quantity is None instead of trusting in_stock=False.
        if it.get("total_quantity") is None:
            tally["stock_unknown"] += 1
    n = len(items)
    # Threshold: half the items (systemic drift), but ALWAYS warn when a single
    # item is affected in a 1-item result — wb_card([sku]) / a 1-hit search must
    # not silently drop a real price_zero/title_missing warning (audit 2026-06-01
    # CONFIRMED: max(2, n//2) needed 2 hits so n==1 drift was suppressed).
    threshold = max(1, n // 2)
    return [
        f"{code}: {hits}/{n} items affected (likely schema drift)" for code, hits in tally.items() if hits >= threshold
    ]


def _checked_card_items(products: list[Any], wanted: set[int]) -> tuple[list[dict[str, Any]], list[str]]:
    """Bind public API cards to requested SKUs before trusting or caching the batch."""
    items: list[dict[str, Any]] = []
    rejected = 0
    unpriced_stock = 0
    for product in products:
        if not isinstance(product, dict):
            rejected += 1
            continue
        nm_id = product.get("id")
        if isinstance(nm_id, str):
            digits = nm_id.strip()
            nm_id = R.coerce_int(digits) if digits.isascii() and digits.isdecimal() else None
        if isinstance(nm_id, bool) or not isinstance(nm_id, int) or nm_id not in wanted:
            rejected += 1
            continue
        item = _card_item_dict(product)
        quantity = item["total_quantity"]
        if quantity is not None and quantity > 0 and item["price_rub"] is None:
            unpriced_stock += 1
        items.append({**item, "nm_id": nm_id})

    warnings = _aggregate_offer_warnings(items)
    if rejected:
        message = f"card_id_mismatch: {rejected}/{len(products)} returned rows lack a requested WB product ID"
        if not items:
            raise ParserDriftError(message, provider="wb")
        warnings.insert(0, message)
    if unpriced_stock:
        # Even one bad amount can hide the best offer. Do not apply the systemic
        # warning threshold used by search and category listings to this check.
        warnings.append(f"price_missing: {unpriced_stock}/{len(items)} cards have positive stock but no sellable price")
    return items, warnings


def _wb_review_date_ts(created: object) -> float:
    """Parse WB ISO createdDate to a unix ts for tiebreak sorting (0 if absent
    or non-string — a drifted numeric/None date must not crash the sort key,
    audit wave-2)."""
    if not isinstance(created, str) or not created:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _recover_search_ids(ids: Any) -> list[int]:
    """PURE: recover numeric product ids from a search-goods response (no network).

    Factored from wb_search STEP 2 (audit 2026-06-01) so wb_selfcheck can assert
    the id-list shape offline. Handles the live shapes the wb_search drift-guard
    already covers: bare ints, numeric strings, and id-objects ({id|nmId|nm_id}).
    """
    out: list[int] = []
    if not isinstance(ids, list):
        return out

    def _as_int(s: str) -> int | None:
        # str.isdigit() is True for non-decimal Unicode digits (e.g. '²') that
        # int() rejects — guard with int() in a try so a hostile id string can
        # never crash the canary (audit 2026-06-01 CRASH_HANG).
        s = s.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None

    for i in ids:
        if isinstance(i, bool):
            continue
        if isinstance(i, int):
            if i > 0:
                out.append(i)
        elif isinstance(i, str):
            v = _as_int(i)
            if v is not None and v > 0:
                out.append(v)
        elif isinstance(i, dict):
            cand = R.first_present(i, "id", "nmId", "nm_id")
            if isinstance(cand, bool):
                continue
            if isinstance(cand, int):
                if cand > 0:
                    out.append(cand)
            elif isinstance(cand, str):
                v = _as_int(cand)
                if v is not None and v > 0:
                    out.append(v)
    return out


WB_SITE = "https://www.wildberries.ru"


def _category_page_url(raw: Any) -> str:
    """The menu's site-relative path as a full https://www.wildberries.ru link; anything else is dropped."""
    return page_link(raw, WB_SITE, BY_NAME["wildberries"].page_hosts)


def _menu_node(raw: Any, depth: int, budget: list[int], max_depth: int) -> WbCategoryNode | None:
    """Convert one raw menu entry into a bounded WbCategoryNode.

    ``budget`` is a single-element list used as a mutable counter: the whole
    traversal shares one node allowance so a wide subtree cannot blow the
    response size. Returns None once the budget is exhausted.
    """
    if budget[0] <= 0 or not isinstance(raw, dict):
        return None
    budget[0] -= 1

    raw_children = raw.get("childs")
    children_list = raw_children if isinstance(raw_children, list) else []

    children: list[WbCategoryNode] = []
    if depth < max_depth:
        for child in children_list:
            node = _menu_node(child, depth + 1, budget, max_depth)
            if node is None:
                break
            children.append(node)

    return WbCategoryNode(
        id=R.coerce_int(R.first_present(raw, "id", default=None)),
        name=_decode_mojibake(R.first_present(raw, "name", default="")),
        url=_category_page_url(R.first_present(raw, "url", default="")),
        shard=str(R.first_present(raw, "shard", default="") or ""),
        query=str(R.first_present(raw, "query", default="") or ""),
        depth=depth,
        children_count=len(children_list),
        children=children,
    )


def _find_menu_subtree(nodes: list[Any], needle: str) -> dict | None:
    """Breadth-first search for a category by name, url or id.

    Breadth-first on purpose: a short query like "обувь" should resolve to the
    top-level section, not to whichever deep subcategory happens to match first.
    """
    needle_low = needle.strip().lower()
    queue: list[Any] = list(nodes)
    while queue:
        node = queue.pop(0)
        if not isinstance(node, dict):
            continue
        name = _decode_mojibake(node.get("name", "")).strip().lower()
        url = str(node.get("url") or "").strip().lower()
        node_id = str(node.get("id") or "")
        if needle_low in (name, url, node_id) or url.endswith(f"/{needle_low}"):
            return node
        children = node.get("childs")
        if isinstance(children, list):
            queue.extend(children)
    return None


def _fallback_failure_text(exc: Exception) -> str:
    """Name a fallback failure by code and message, never by a raw envelope."""
    if isinstance(exc, ToolError):
        try:
            decoded = json.loads(str(exc))
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(decoded, dict):
                code = decoded.get("error")
                message = decoded.get("message")
                if isinstance(code, str) and isinstance(message, str):
                    return f"{code}: {message}"
                if isinstance(code, str):
                    return code
    return str(exc)


def _sort_and_slice_reviews(pool: list[dict[str, Any]], limit: int, sort_mode: str) -> list[dict[str, Any]]:
    def _val(f: dict[str, Any]) -> int:
        v = R.coerce_int(f.get("productValuation"))
        return v if v is not None else 0

    if sort_mode == "worst":
        pool.sort(key=lambda f: (_val(f) or 99, -_wb_review_date_ts(f.get("createdDate"))))
    elif sort_mode == "best":
        pool.sort(key=lambda f: (-_val(f), -_wb_review_date_ts(f.get("createdDate"))))
    return [
        {
            "rating": f.get("productValuation"),
            "text": _decode_mojibake(f.get("text", ""))[:1500],
            "pros": _decode_mojibake(f.get("pros", ""))[:500],
            "cons": _decode_mojibake(f.get("cons", ""))[:500],
            "date": f.get("createdDate"),
        }
        for f in pool[:limit]
    ]


def _parse_question_row(raw: dict[str, Any], answered_only: bool) -> dict[str, Any] | None:
    answer = raw.get("answer")
    answer = answer if isinstance(answer, dict) else {}
    answer_text = _normalise_ws(_decode_mojibake(answer.get("text")))
    if answered_only and not answer_text:
        return None
    return {
        "question_id": str(raw.get("id") or ""),
        "text": _normalise_ws(_decode_mojibake(raw.get("text")))[:1500],
        "date": raw.get("createdDate"),
        "answered": bool(answer_text),
        "answer_text": answer_text[:1500],
        "answer_date": answer.get("createDate"),
        "nm_id": R.coerce_int(raw.get("nmId")),
    }


# START_BLOCK_API_RESPONSES


def _is_edge_wall(text: str | None) -> bool:
    """True when a JSON endpoint answered with an HTML page instead.

    WB's edge serves a wall page rather than a status when it decides the client
    is a bot — the banner is Angie, and a missing ``dest`` is only one of several
    ways to earn it. Every caller classifies it as a block, so the transport seam
    must not count it as a successful read: a wall recorded as a success would
    also be cached, and a cached wall keeps failing for the whole TTL.
    """

    if not text:
        return False
    return "<html" in text[:200].lower()


# WB's edge refuses a client outright with these statuses. 498 is WB's own
# anti-bot code; 429 is deliberately absent because waiting, not a browser,
# is the fix for a rate limit.
_WB_API_REFUSAL_STATUSES = frozenset({401, 403, 498})


def _api_refusal_reason(status_code: int, text: str | None) -> str | None:
    if status_code in _WB_API_REFUSAL_STATUSES:
        return f"HTTP {status_code}"
    return f"HTML wall, HTTP {status_code}" if status_code != 429 and _is_edge_wall(text) else None


def _extract_v9_products(v9_obj: dict[str, Any]) -> tuple[list[Any] | None, int | None]:
    raw_products = v9_obj.get("products")
    if not isinstance(raw_products, list):
        nested = v9_obj.get("data")
        if isinstance(nested, dict) and isinstance(nested.get("products"), list):
            raw_products = nested["products"]
    if not isinstance(raw_products, list):
        return None, None
    # An overall total cannot be negative, fractional, or smaller than this very page.
    metadata = v9_obj.get("metadata")
    for value in (v9_obj.get("total"), metadata.get("total") if isinstance(metadata, dict) else None):
        if isinstance(value, float) and not value.is_integer():
            continue
        total = R.coerce_int(value)
        if total is not None and total >= len(raw_products):
            return raw_products, total
    return raw_products, None


type _V9Outcome = (
    tuple[Literal["dom_fallback", "refused", "transport_down", "parser_drift"], str]
    | tuple[Literal["rate_limited"]]
    | tuple[Literal["page"], list[Any], int | None]
)


def _classify_v9_response(status_code: int, text: str | None, err: str | None, *, dom_fallback: bool) -> _V9Outcome:
    """Classify one completed read. Only a page, including an empty one, supplies a product list."""
    if (reason := _api_refusal_reason(status_code, text)) is not None:
        return ("dom_fallback", reason) if dom_fallback else ("refused", reason)
    if status_code == 429:
        return ("rate_limited",)
    if err or status_code != 200:
        return "transport_down", err or f"wb_search v9: HTTP {status_code}"

    try:
        v9_data = json.loads(text or "")
    except json.JSONDecodeError as exc:
        return "parser_drift", f"wb_search v9: invalid JSON: {exc}"
    v9_obj, v9_shape_error = _expect_json_object(v9_data, "wb_search v9 response")
    if v9_shape_error or v9_obj is None:
        return "parser_drift", "wb_search v9: unexpected response shape"
    raw_products, parsed_total = _extract_v9_products(v9_obj)
    if raw_products is None:
        return "parser_drift", "wb_search v9: no products array in response"
    return "page", raw_products, parsed_total


# END_BLOCK_API_RESPONSES
