"""Multi-item shopping basket comparison: pure aggregation, size guard and bounded async runner.

Pure functions in this module take already-gathered per-item ``CompareResponse``
objects and compute per-store single-checkout totals, coverage flags and the
optimal split-store basket without any I/O or zero-price fabrication. The async
runner fans out 2..15 items under bounded concurrency through ``compare_prices``
(and its ``isolation.py`` cooldown/timeout isolation).
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate 2..15 shopping basket items, run per-item comparisons with bounded concurrency,
#          purely aggregate single-store totals (full coverage first, never 0 for missing items) and
#          optimal split-store totals/savings, and bound serialized JSON under ANSWER_CHAR_LIMIT.
# SCOPE: Typed BasketResponse models, pure validation/aggregation/size-fitting math, and bounded asyncio runner;
#        no direct HTTP/CDP calls, no connector imports, no stdout.
# REQUIREMENTS: R-COMPARE-BASKET; R-NO-FABRICATION; R-INTERFACE-GUARDS.output-size.
# DEPENDS: compare_connector.decide (ANSWER_CHAR_LIMIT, comparable_offers); compare_connector.models_output;
#          compare_connector.unit_price (SortBy); Pydantic; stdlib asyncio, collections.abc, json, math, os.
# LINKS: M-COMPARE-BASKET; M-COMPARE-DECIDE; M-COMPARE; R-COMPARE-BASKET; R-NO-FABRICATION; R-INTERFACE-GUARDS.output-size.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# BasketOfferRef / BasketItemSummary / StoreBasketTotal / BasketResponse: Typed basket output models.
# validate_basket_items: Enforce 2..15 distinct non-blank item queries (2..200 chars each).
# parse_basket_concurrency: Parse COMPARE_BASKET_CONCURRENCY bounded to 1..5 (default 3).
# aggregate_basket: Pure single-store totals, coverage ranking, optimal split total and split savings.
# fit_basket_response: Bound BasketResponse JSON under ANSWER_CHAR_LIMIT without corrupting totals.
# run_compare_basket: Execute per-item comparisons under an asyncio.Semaphore and aggregate results.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel, Field, field_validator

from compare_connector.decide import ANSWER_CHAR_LIMIT, comparable_offers
from compare_connector.models_output import CompareResponse, MarketOffer
from compare_connector.unit_price import SortBy

BASKET_MIN_ITEMS = 2
BASKET_MAX_ITEMS = 15
BASKET_ITEM_MIN_LEN = 2
BASKET_ITEM_MAX_LEN = 200
DEFAULT_BASKET_CONCURRENCY = 3
MAX_BASKET_CONCURRENCY = 5

__all__ = [
    "BASKET_MAX_ITEMS",
    "BASKET_MIN_ITEMS",
    "DEFAULT_BASKET_CONCURRENCY",
    "BasketItemSummary",
    "BasketOfferRef",
    "BasketResponse",
    "StoreBasketTotal",
    "aggregate_basket",
    "fit_basket_response",
    "parse_basket_concurrency",
    "run_compare_basket",
    "validate_basket_items",
]


# START_BLOCK_BASKET_MODELS
def _positive_finite(value: object) -> object:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
        return num if math.isfinite(num) and num > 0 else None
    return value


def _non_negative_finite(value: object) -> object:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
        return num if math.isfinite(num) and num >= 0 else None
    return value


class BasketOfferRef(BaseModel):
    """Compact comparable offer selected for one basket item."""

    source: str = Field(default="", description="Canonical marketplace source of the offer.")
    product_id: str = Field(default="", description="Marketplace-native product id for follow-up verification.")
    variant_id: str = Field(default="", description="Sellable variant/SKU id when exposed separately.")
    title: str = Field(default="", description="Product title as the marketplace lists it.")
    price_rub: float | None = Field(
        default=None,
        description="Everyday (or landed) RUB checkout price; None when absent, never 0.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Price per canonical unit (kg, l, or pcs) in roubles; None when quantity is absent.",
    )
    unit_price_unit: str | None = Field(
        default=None,
        description="Canonical unit ('kg', 'l', or 'pcs'); None when absent.",
    )
    package_quantity: float | None = Field(
        default=None,
        description="Explicit package quantity in unit_price_unit; None when absent.",
    )
    in_stock: bool | None = Field(default=None, description="Stock status when reported.")
    url: str = Field(default="", description="Direct product URL.")

    @field_validator("price_rub", "unit_price_rub", "package_quantity", mode="before")
    @classmethod
    def _check_positive(cls, value: object) -> object:
        return _positive_finite(value)


class BasketItemSummary(BaseModel):
    """Comparable pricing summary for one item in the shopping basket."""

    query: str = Field(default="", description="Normalized item query.")
    best_offer: BasketOfferRef | None = Field(
        default=None,
        description="Best comparable offer (cheapest_comparable) across all queried stores, or None.",
    )
    store_prices_rub: dict[str, float] = Field(
        default_factory=dict,
        description="Per-store best comparable checkout price in roubles; stores without a comparable match are omitted.",
    )
    complete: bool = Field(default=False, description="True only when every queried store answered ok for this item.")
    sources_failed: list[str] = Field(
        default_factory=list,
        description="Stores that failed, timed out or were blocked while querying this item.",
    )
    warnings: list[str] = Field(default_factory=list, description="Notable warnings from this item's comparison.")


class StoreBasketTotal(BaseModel):
    """Single-store checkout summary across all basket items."""

    source: str = Field(default="", description="Canonical marketplace source.")
    complete_coverage: bool = Field(
        default=False,
        description="True only when this store has a comparable offer for every requested item.",
    )
    matched_items: list[str] = Field(
        default_factory=list,
        description="Basket item queries with a comparable offer at this store.",
    )
    missing_items: list[str] = Field(
        default_factory=list,
        description="Basket item queries lacking a comparable offer at this store (never priced as 0).",
    )
    total_rub: float | None = Field(
        default=None,
        description="Sum of matched items' comparable checkout prices in roubles; None when zero items matched, never 0.",
    )
    item_prices_rub: dict[str, float] = Field(
        default_factory=dict,
        description="Per-item comparable checkout price in roubles at this store (matched items only).",
    )

    @field_validator("total_rub", mode="before")
    @classmethod
    def _check_total(cls, value: object) -> object:
        return _positive_finite(value)


class BasketResponse(BaseModel):
    """Multi-item basket comparison: single-store totals vs optimal split-store basket."""

    items: list[BasketItemSummary] = Field(
        default_factory=list,
        description="Per-item best comparable offer and per-store comparable prices.",
    )
    sources_queried: list[str] = Field(default_factory=list, description="Marketplaces queried for the basket.")
    sort_by: str = Field(default="price", description="Per-item ranking basis ('price' or 'unit_price').")
    complete: bool = Field(
        default=False,
        description="True only when every queried store answered ok for every item in the basket.",
    )
    single_store_totals: list[StoreBasketTotal] = Field(
        default_factory=list,
        description=(
            "Per-store totals ranked with full-coverage stores first (lowest total_rub), "
            "then partial stores (most matched items, lowest total_rub), then zero-coverage stores."
        ),
    )
    best_single_store: str | None = Field(
        default=None,
        description="Cheapest single store covering all basket items, or None if no store covers all items.",
    )
    best_single_store_total_rub: float | None = Field(
        default=None,
        description="Checkout total in roubles at best_single_store, or None if no store covers all items.",
    )
    split_basket_total_rub: float | None = Field(
        default=None,
        description=(
            "Sum of best comparable checkout prices across all stores for matched items; "
            "None if zero items matched. Check split_complete before treating as a full-basket total."
        ),
    )
    split_complete: bool = Field(
        default=False,
        description="True only when every basket item has at least one comparable offer across queried stores.",
    )
    split_missing_items: list[str] = Field(
        default_factory=list,
        description="Basket items with no comparable offer in any queried store.",
    )
    split_savings_rub: float | None = Field(
        default=None,
        description=(
            "Savings of the optimal split basket vs best_single_store_total_rub in roubles; "
            "None if no single store covers all items."
        ),
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Basket-level warnings (incomplete store coverage, unmatched items, partial sources, trimming).",
    )
    server_version: str = Field(default="", description="Connector version.")

    @field_validator("best_single_store_total_rub", "split_basket_total_rub", mode="before")
    @classmethod
    def _check_positive_totals(cls, value: object) -> object:
        return _positive_finite(value)

    @field_validator("split_savings_rub", mode="before")
    @classmethod
    def _check_savings(cls, value: object) -> object:
        return _non_negative_finite(value)


# END_BLOCK_BASKET_MODELS


# START_BLOCK_PURE_VALIDATION_AND_AGGREGATION
def validate_basket_items(items: Sequence[str]) -> list[str]:
    """Validate and normalize 2..15 distinct basket item queries, raising ValueError on bad input."""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ValueError(f"items must be a list of {BASKET_MIN_ITEMS}..{BASKET_MAX_ITEMS} product queries")
    if len(items) < BASKET_MIN_ITEMS or len(items) > BASKET_MAX_ITEMS:
        raise ValueError(
            f"items must contain between {BASKET_MIN_ITEMS} and {BASKET_MAX_ITEMS} queries (got {len(items)})"
        )

    normalized: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(items):
        if not isinstance(raw, str):
            raise ValueError(f"items[{index}] must be a string")
        text = raw.strip()
        if len(text) < BASKET_ITEM_MIN_LEN or len(text) > BASKET_ITEM_MAX_LEN:
            raise ValueError(
                f"items[{index}] must be between {BASKET_ITEM_MIN_LEN} and {BASKET_ITEM_MAX_LEN} characters"
            )
        key = text.casefold()
        if key in seen:
            raise ValueError(f"items contains duplicate query {text!r}; each basket entry must be distinct")
        seen.add(key)
        normalized.append(text)
    return normalized


def parse_basket_concurrency(raw: str | None = None) -> int:
    """Resolve bounded per-item concurrency (1..5, default 3) from COMPARE_BASKET_CONCURRENCY."""
    value = os.environ.get("COMPARE_BASKET_CONCURRENCY") if raw is None else raw
    if value is None or not value.strip():
        return DEFAULT_BASKET_CONCURRENCY
    try:
        parsed = int(value.strip())
    except ValueError:
        return DEFAULT_BASKET_CONCURRENCY
    return max(1, min(MAX_BASKET_CONCURRENCY, parsed))


def _offer_ref(offer: MarketOffer) -> BasketOfferRef:
    return BasketOfferRef(
        source=offer.source,
        product_id=offer.product_id,
        variant_id=offer.variant_id,
        title=offer.title,
        price_rub=offer.price_rub,
        unit_price_rub=offer.unit_price_rub,
        unit_price_unit=offer.unit_price_unit,
        package_quantity=offer.package_quantity,
        in_stock=offer.in_stock,
        url=offer.url,
    )


def _store_best_comparable_prices(
    query: str,
    response: CompareResponse,
    *,
    in_stock_only: bool,
    sort_by: SortBy,
) -> dict[str, float]:
    """Best comparable checkout price per store for one item, never substituting 0 for missing stores."""
    comparable = comparable_offers(query, response.offers, in_stock_only=in_stock_only, sort_by=sort_by)
    per_store: dict[str, float] = {}
    for offer in comparable:
        if offer.source in per_store:
            continue
        if offer.price_rub is not None and math.isfinite(offer.price_rub) and offer.price_rub > 0:
            per_store[offer.source] = offer.price_rub
    winner = response.cheapest_comparable
    if (
        winner is not None
        and winner.source
        and winner.source not in per_store
        and winner.price_rub is not None
        and math.isfinite(winner.price_rub)
        and winner.price_rub > 0
    ):
        per_store[winner.source] = winner.price_rub
    return per_store


# START_CONTRACT: aggregate_basket
# PURPOSE: R-COMPARE-BASKET.math / R-NO-FABRICATION: purely compute single-store totals, coverage flags and optimal split basket.
# INPUTS: Normalized item queries, aligned per-item CompareResponse objects, queried source list, in_stock_only, sort_by, server_version.
# OUTPUTS: BasketResponse with full-coverage stores ranked first, split_basket_total_rub and split_savings_rub (None without full store).
# SIDE_EFFECTS: None; zero I/O, never substitutes 0 for missing items.
def aggregate_basket(
    items: Sequence[str],
    responses: Sequence[CompareResponse],
    *,
    sources_queried: Sequence[str],
    in_stock_only: bool = False,
    sort_by: SortBy = "price",
    server_version: str = "",
) -> BasketResponse:
    """Aggregate per-item CompareResponse objects into single-store and optimal split-store totals."""
    ordered_sources = list(dict.fromkeys(sources_queried))
    summaries: list[BasketItemSummary] = []
    store_item_prices: dict[str, dict[str, float]] = {source: {} for source in ordered_sources}
    partial_items: list[str] = []

    for query, response in zip(items, responses, strict=True):
        per_store = _store_best_comparable_prices(query, response, in_stock_only=in_stock_only, sort_by=sort_by)
        for source, price in per_store.items():
            store_item_prices.setdefault(source, {})[query] = price
        failed = [outcome.source for outcome in response.source_outcomes if outcome.status != "ok"]
        if not response.complete:
            partial_items.append(query)
        winner = response.cheapest_comparable
        best_ref = _offer_ref(winner) if winner is not None and winner.price_rub is not None else None
        summaries.append(
            BasketItemSummary(
                query=query,
                best_offer=best_ref,
                store_prices_rub=per_store,
                complete=response.complete,
                sources_failed=failed,
                warnings=list(response.warnings[:3]),
            )
        )

    store_totals: list[StoreBasketTotal] = []
    all_sources = list(dict.fromkeys([*ordered_sources, *store_item_prices.keys()]))
    for source in all_sources:
        prices = store_item_prices.get(source, {})
        matched = [query for query in items if query in prices]
        missing = [query for query in items if query not in prices]
        raw_total = sum(prices[query] for query in matched) if matched else None
        total = round(raw_total, 2) if raw_total is not None and math.isfinite(raw_total) and raw_total > 0 else None
        store_totals.append(
            StoreBasketTotal(
                source=source,
                complete_coverage=(len(missing) == 0 and len(matched) == len(items)),
                matched_items=matched,
                missing_items=missing,
                total_rub=total,
                item_prices_rub={query: prices[query] for query in matched},
            )
        )

    # Full-coverage stores rank first by lowest total_rub; partial stores rank by most matched items then lowest total_rub.
    store_totals.sort(
        key=lambda row: (
            0 if row.complete_coverage else 1,
            -len(row.matched_items),
            row.total_rub if row.total_rub is not None else float("inf"),
            row.source,
        )
    )

    split_prices: list[float] = []
    split_missing: list[str] = []
    for summary in summaries:
        if summary.best_offer is not None and summary.best_offer.price_rub is not None:
            split_prices.append(summary.best_offer.price_rub)
        else:
            split_missing.append(summary.query)

    split_complete = len(split_missing) == 0 and len(split_prices) == len(items)
    raw_split = sum(split_prices) if split_prices else None
    split_total = round(raw_split, 2) if raw_split is not None and math.isfinite(raw_split) and raw_split > 0 else None

    full_stores = [row for row in store_totals if row.complete_coverage and row.total_rub is not None]
    best_single: StoreBasketTotal | None = full_stores[0] if full_stores else None
    best_single_source = best_single.source if best_single is not None else None
    best_single_total = best_single.total_rub if best_single is not None else None

    split_savings: float | None = None
    if best_single_total is not None and split_complete and split_total is not None:
        split_savings = round(max(0.0, best_single_total - split_total), 2)

    warnings: list[str] = []
    if partial_items:
        warnings.append(
            f"partial: {len(partial_items)} of {len(items)} item(s) had failed/blocked sources — "
            "missing store prices may reflect source failures rather than absence"
        )
    if split_missing:
        warnings.append(
            f"unmatched_items: {len(split_missing)} of {len(items)} item(s) had no comparable offer in any queried "
            f"store ({', '.join(split_missing[:5])}); totals cover matched items only"
        )
    if best_single is None:
        warnings.append(
            f"incomplete_coverage: no single store matched all {len(items)} items; "
            "single_store_totals list matched sums only and split_savings_rub is null"
        )

    return BasketResponse(
        items=summaries,
        sources_queried=ordered_sources,
        sort_by=sort_by,
        complete=not partial_items,
        single_store_totals=store_totals,
        best_single_store=best_single_source,
        best_single_store_total_rub=best_single_total,
        split_basket_total_rub=split_total,
        split_complete=split_complete,
        split_missing_items=split_missing,
        split_savings_rub=split_savings,
        warnings=warnings,
        server_version=server_version,
    )


# END_CONTRACT: aggregate_basket


def _basket_json_size(response: BasketResponse) -> int:
    return len(json.dumps(response.model_dump(mode="json"), ensure_ascii=False))


def fit_basket_response(response: BasketResponse, limit: int = ANSWER_CHAR_LIMIT) -> BasketResponse:
    """Keep BasketResponse within ``limit`` JSON characters without altering numeric totals."""
    if _basket_json_size(response) <= limit:
        return response

    trim_notes: list[str] = []
    current = response

    # Stage 1: drop per-item warning copies (top-level warnings stay).
    if any(item.warnings for item in current.items):
        current = current.model_copy(
            update={"items": [item.model_copy(update={"warnings": []}) for item in current.items]}
        )
        trim_notes.append("per-item warnings omitted")

    # Stage 2: shorten long offer titles/URLs while preserving ids, prices and unit fields.
    if _basket_json_size(current) > limit:
        short_items: list[BasketItemSummary] = []
        for item in current.items:
            if item.best_offer is not None:
                ref = item.best_offer.model_copy(
                    update={"title": item.best_offer.title[:100], "url": item.best_offer.url[:140]}
                )
                short_items.append(item.model_copy(update={"best_offer": ref}))
            else:
                short_items.append(item)
        current = current.model_copy(update={"items": short_items})
        trim_notes.append("offer titles/URLs shortened")

    # Stage 3: drop duplicated per-item price maps inside single_store_totals (totals/matched/missing stay intact).
    if _basket_json_size(current) > limit:
        current = current.model_copy(
            update={
                "single_store_totals": [
                    row.model_copy(update={"item_prices_rub": {}}) for row in current.single_store_totals
                ]
            }
        )
        trim_notes.append("per-store item_prices_rub omitted")

    # Stage 4: drop store_prices_rub on items if still huge.
    if _basket_json_size(current) > limit:
        current = current.model_copy(
            update={"items": [item.model_copy(update={"store_prices_rub": {}}) for item in current.items]}
        )
        trim_notes.append("per-item store_prices_rub omitted")

    # Stage 5: drop lowest-ranked store rows from the tail while preserving best_single_store.
    totals = list(current.single_store_totals)
    omitted_stores = 0
    while len(totals) > 1 and _basket_json_size(current.model_copy(update={"single_store_totals": totals})) > limit:
        totals.pop()
        omitted_stores += 1
    if omitted_stores:
        current = current.model_copy(update={"single_store_totals": totals})
        trim_notes.append(f"{omitted_stores} trailing store row(s) omitted")

    note = f"info:basket_trimmed: {', '.join(trim_notes)} to stay under {limit} characters"
    candidate = current.model_copy(update={"warnings": [*current.warnings, note]})
    while len(candidate.warnings) > 1 and _basket_json_size(candidate) > limit:
        candidate = candidate.model_copy(update={"warnings": [*candidate.warnings[:-2], note]})
    return candidate


# END_BLOCK_PURE_VALIDATION_AND_AGGREGATION


# START_BLOCK_ASYNC_RUNNER
async def run_compare_basket(
    items: Sequence[str],
    price_one: Callable[[str], Awaitable[CompareResponse]],
    *,
    sources_queried: Sequence[str],
    in_stock_only: bool = False,
    sort_by: SortBy = "price",
    server_version: str = "",
    concurrency: int | None = None,
) -> BasketResponse:
    """Run per-item comparisons with bounded concurrency and return a size-bounded BasketResponse."""
    max_concurrent = (
        parse_basket_concurrency() if concurrency is None else max(1, min(MAX_BASKET_CONCURRENCY, concurrency))
    )
    semaphore = asyncio.Semaphore(max_concurrent)

    async def _run_item(item_query: str) -> CompareResponse:
        async with semaphore:
            return await price_one(item_query)

    tasks = [asyncio.create_task(_run_item(item)) for item in items]
    try:
        responses = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    aggregated = aggregate_basket(
        items,
        responses,
        sources_queried=sources_queried,
        in_stock_only=in_stock_only,
        sort_by=sort_by,
        server_version=server_version,
    )
    return fit_basket_response(aggregated)


# END_BLOCK_ASYNC_RUNNER
