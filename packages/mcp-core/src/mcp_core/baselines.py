"""Golden structural signatures: one reader for captures and already-fetched canary data."""
# START_MODULE_CONTRACT
# PURPOSE: Detect changes to parser-critical paths and types, never comparing volatile values.
# SCOPE: Pure bounded projection, diagnostics, and an in-memory canary observation context.
# DEPENDS: M-RESILIENCE,M-STRUCTURAL; stdlib collections.abc,contextlib,typing.
# LINKS: M-BASELINES; R-GOLDEN-BASELINES.compare; R-GOLDEN-BASELINES.selfcheck; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FIELDS: Closed vocabulary: even an upstream dictionary key can be personal data.
# fingerprint: Keep bounded, normalized paths/types; never persist the payload.
# compare_shapes: Require the pinned fixture contract, with explicit live tolerance.
# observations: Collect only shape evidence from the current selfcheck.
# END_MODULE_MAP

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from mcp_core import resilience as R
from mcp_core.structural import watching

Shape = dict[str, str]

# START_BLOCK_PROJECTION
# Unlike a regex for identifier-shaped keys this also excludes arbitrary seller
# text, dictionary IDs, regions and metadata. Adding a new business dimension
# is a reviewed code change. A moved/renamed path outside this set is reported
# as the disappearance of the known binding, not printed as an arbitrary key.
_FIELD_NAMES = """items products product data result results catalog content body search category categories children
    offers offerData offersSerialized offer favoriteOffer variants sizes stocks goods list rows hits
    materialPrices priceData stockData productId itemId id nmId nm_id product_id item_id offer_id
    public_id article sku skuId sku_id slug plu code uid alias good_id name title url urlPath
    price price_rub price_cny price_native price_cash_rub price_original_rub old_price_rub price_old_rub
    price_with_plus price_original price_before_discount_rub price_kind price_unit price_text price_texts
    price_meta old_price_text club_price_text attached other prices currentPrice priceRub priceDetailed
    priceTag priceBlock priceRegular salePriceU priceU salePrice oldPrice basePrice promoPrice price_amount
    cost costRegular amount value basic grossPrice currency price_per_100g_rub price_per_kg
    wholesale_price_rub card_price_rub min_price_rub max_price_rub unit_price_rub plus_price_rub
    booking_price_rub first_order_price_rub discount_percent promo_price_rub promo promo_condition
    promotion discountPercent discounts loyaltyPriceData tiers wholesale_tiers price_tiers partner_offers
    stock in_stock inStock available is_available availability stock_status totalQuantity total_quantity
    quantity soldOut isOutOfStock status availability_text available_online available_offline
    specs attributes properties features characteristics parameters brand mpn weight_g volume_ml
    rating rating_count rating_score review_count review_rating reviews reviews_count feedbacks
    feedback_count questions question answer text pros cons score stars valuation count returned
    total totalCount total_count total_available pagination totalNumberOfResults has_next_page
    masterData balanceState unitName uom regular placement_type retail discounted_price full_title
    main priceSimple cards pagenData element_count feed productPromoted data item
    included success summary customerPrice priceLabel bargainTerms priceRur priceTotalRur priceTotal
    fullUrl sale current final_price finalPrice goods_id goodsId goodsName link
    webUrl main_price id_goods price_wmr price_wmz price_wme layoutItems cacheProducts longTitle
    deepLink blocks header menu_item detailed_data place imt_id options compositions
    game_id game_name sections section_id section_name card_price brandName skuId
    widgetStates webPrice webProductHeading webReviewProductScore searchResultsV2"""
FIELDS = frozenset(_FIELD_NAMES.split())
REPUTATION = frozenset({"rating_score", "rating_count"})
TYPES = frozenset({"str", "number", "bool", "null", "array", "object", "other"})
_MAPS = frozenset({"specs", "attributes", "properties", "features", "characteristics", "parameters"})
# These collections describe one product, not the listing envelope itself.
# The array is structural; whether this product has any rows is not.
_DETAIL_ARRAYS = _MAPS | {"tiers", "wholesale_tiers", "price_tiers", "partner_offers"}
_WIDGETS = frozenset({"webPrice", "webProductHeading", "webReviewProductScore", "searchResultsV2"})


def _project(value: Any, key: str, depth: int, budget: list[int]) -> Any:
    budget[0] -= 1
    if budget[0] < 0 or depth < 0:
        raise ValueError("structural projection limit")
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if isinstance(value, Mapping):
        if key == "seller":
            # Public reputation only; profile names, identifiers and links are data.
            return {k: _project(v, k, depth - 1, budget) for k, v in value.items() if k in REPUTATION}
        if key in _MAPS and key != "attributes":
            return {}  # property names are data; only the container is contractual
        if key == "widgetStates":
            return {
                prefix: _project(body, prefix, depth - 1, budget)
                for name, body in value.items()
                if isinstance(name, str)
                for prefix in R.widget_prefixes({name: None}) & _WIDGETS
            }
        return {
            name: _project(child, name, depth - 1, budget)
            for name, child in value.items()
            if name in FIELDS or (name == "seller" and not key and "active_items" in value)
        }
    if isinstance(value, (tuple, list)):
        return [_project(child, key, depth - 1, budget) for child in value]
    return value


def fingerprint(payload: Any) -> Shape:
    """Union row types; changing a number of rows or integral/fractional prices is not drift."""
    filtered = _project(payload, "", 12, [50_000])
    tags: dict[str, set[str]] = {}
    for entry in R.shape_signature(filtered, max_depth=14):
        path, _, tag = entry.rpartition(":")
        if path == ".":
            continue
        kind = {"int": "number", "float": "number", "empty_array": "array", "empty_object": "object"}.get(tag, tag)
        tags.setdefault(path, set()).add(kind if kind in TYPES else "other")
    return {path: "|".join(sorted(values)) for path, values in sorted(tags.items())}


# END_BLOCK_PROJECTION
# START_BLOCK_DIAGNOSIS
_IDENTITY = frozenset({"id", "nm_id", "nmId", "product_id", "item_id", "sku", "productId", "offer_id", "title", "name"})
_STOCK = frozenset(
    {
        "stock",
        "stockData",
        "stocks",
        "quantity",
        "totalQuantity",
        "total_quantity",
        "available",
        "in_stock",
        "is_available",
        "availability",
    }
)
_MONEY = frozenset(
    {
        "price",
        "price_rub",
        "price_cny",
        "price_native",
        "price_text",
        "prices",
        "priceData",
        "priceTag",
        "cost",
        "price_amount",
        "min_price_rub",
        "webPrice",
    }
)


def impact(path: str) -> str:
    lower = path.lower()
    if any(word in lower for word in ("price", "cost", "promo", "discount", "currency")):
        return "price or promotion"
    if any(word in lower for word in ("stock", "quantit", "availab", "soldout")):
        return "stock or availability"
    if any(word in lower for word in ("review", "feedback", "rating", "question")):
        return "review data"
    if path.split(".")[-1].removesuffix("[]") in _MAPS:
        return "product specifications"
    return "catalogue or item identity"


def _required(path: str) -> bool:
    leaf = path.split(".")[-1].removesuffix("[]")
    return (
        leaf in _IDENTITY
        or leaf in _MONEY
        or leaf in _STOCK
        or leaf in _DETAIL_ARRAYS
        or leaf in {"items", "products", "webProductHeading"}
    )


def _detail_row_count_changed(path: str, expected: str, actual: Mapping[str, str]) -> bool:
    """An empty array fingerprints at its own path; a populated one at its members."""
    container, marker, _ = path.partition("[]")
    # A price-range card can have no concrete shop offers. Do not apply
    # that exception to a listing whose primary envelope is itself offers[].
    detail = container.rsplit(".", 1)[-1] in _DETAIL_ARRAYS or (container == "offers" and "min_price_rub" in actual)
    if marker and detail and actual.get(container) == "array":
        # A union of empty and populated lists must still check the populated rows.
        return not any(p.startswith(container + "[]") for p in actual)
    return (
        expected == "array"
        and path.rsplit(".", 1)[-1] in _DETAIL_ARRAYS
        and any(p.startswith(path + "[]") for p in actual)
    )


def _replaced_leaf(path: str, expected: str, actual: Mapping[str, str]) -> bool:
    """A surviving alias must not mask a scalar replaced by an object (or the converse)."""
    if expected not in {"array", "object", "null"} and any(k.startswith((path + ".", path + "[]")) for k in actual):
        return True
    parent, _, _ = path.rpartition(".")
    return bool(parent and actual.get(parent) in {"number", "bool", "str"})


def _container_types(shape: Mapping[str, str], slots: Mapping[str, str]) -> Shape:
    """Restore implicit container tags only at reviewed bindings.

    A populated object contributes only child paths to shape_signature. If
    the next row retained a scalar at the same path, comparing leaves alone
    would silently certify a mixed scalar/object column. Declared schemas
    also spell out array/object nodes where a capture has only descendants.
    """
    typed = dict(shape)
    for path in shape:
        for marker in re.finditer(r"[.]|\[\]", path):
            parent = path[: marker.start()]
            if parent not in slots:
                continue
            kind = "array" if marker[0] == "[]" else "object"
            tags = set(typed[parent].split("|")) if parent in typed else set()
            typed[parent] = "|".join(sorted(tags | {kind}))
    return typed


def compare_shapes(
    expected: Mapping[str, str],
    actual: Mapping[str, str],
    *,
    live: bool = False,
    raw: bool = False,
    required: tuple[str, ...] = (),
) -> list[str]:
    """Offline: exact critical paths on the same capture. Live: tolerate data variation.

    Existing raw-family checks own alias/empty-container presence; making every
    captured alias mandatory here would undo their tolerant-reader contract.
    Check types on surviving raw bindings and presence on normalized fields.
    """
    issues: list[str] = []
    if live:
        actual = _container_types(actual, expected)
        expected = _container_types(expected, expected)
    entries = {f"{p}:empty_array" if t == "array" else f"{p}:{t}" for p, t in actual.items()}
    for path in R.diff_keys(expected, actual)["missing"]:
        if live:
            if R._emptied_container(path, entries) or _detail_row_count_changed(path, expected[path], actual):
                continue
            if (
                path not in required
                and (raw or not _required(path))
                and not _replaced_leaf(path, expected[path], actual)
            ):
                continue
        issues.append(f"missing {path}:{expected[path]} (renamed or moved; affects {impact(path)})")
    for path in sorted(expected.keys() & actual.keys()):
        want, got = expected[path], actual[path]
        if want == got:
            continue
        if live:
            # A price may be null on a delisted item. A null-only fixture
            # tells us nothing about the non-null type of that optional field.
            kinds = set(want.split("|")) - {"null"}
            other = set(got.split("|")) - {"null"}
            leaf = path.rsplit(".", 1)[-1]
            if not kinds and not raw and leaf in {"price_rub", "price_native", "price_cny", "min_price_rub"}:
                kinds = {"number"}  # normalized money is numeric even if the capture was unpriced
            required_value = leaf in _IDENTITY or (leaf in _DETAIL_ARRAYS and "array" in kinds)
            lost_value = required_value and got == "null" and "null" not in want
            if not lost_value and (not kinds or not other - kinds):
                continue
        issues.append(f"{path}: expected {want}, got {got} (affects {impact(path)})")
    return issues


# END_BLOCK_DIAGNOSIS
# START_BLOCK_OBSERVATIONS
@contextmanager
def observations() -> Iterator[dict[str, Shape]]:
    """Keep only the typed projection. A partial/oversized read is not parser drift."""
    seen: dict[str, Shape] = {}

    def receive(layer: str, payload: Any) -> None:
        key = "probe." + layer
        if key in seen and layer not in {"card", "raw"}:
            return
        try:
            shape = fingerprint(payload)
            # A native search may both fingerprint and check its families.
            # Keep that first binding stable and compare an independently
            # reached card only when the raw projection actually changed.
            if layer == "raw" and key in seen:
                if shape != seen[key]:
                    seen.setdefault("probe.raw_card", shape)
            else:
                seen[key] = shape
        except (ValueError, TypeError, RecursionError):
            seen["unavailable." + layer] = {}

    with watching(receive):
        yield seen


# END_BLOCK_OBSERVATIONS
