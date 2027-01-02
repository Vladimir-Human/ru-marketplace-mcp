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
# KEYWORDS: manual confirmation, timed cooldown, cached search, queued card, legacy store quote, pickup only.
# REQUIREMENTS: R-COMPARE-BASKET; R-COMPARE-BASKET.freshness; R-COMPARE-BASKET.delivery; R-NO-FABRICATION; R-INTERFACE-GUARDS.output-size.
# DEPENDS: compare_connector.basket_lines (plan/quotes/stock); compare_connector.decide; compare_connector.models_output;
#          compare_connector.unit_price, delivery, freshness, grocery_pricing, offer_flow, shopping; mcp_core.errors, sources;
#          Pydantic; stdlib asyncio, contextlib, contextvars, datetime, json, math, os.
# LINKS: M-COMPARE-BASKET; M-COMPARE-DECIDE; M-COMPARE; R-COMPARE-BASKET; R-NO-FABRICATION; R-INTERFACE-GUARDS.output-size;
#        M-COMPARE-FRESHNESS; R-COMPARE-BASKET.interruption; R-OFFER-FRESHNESS.verification; R-CHALLENGE-ACTION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# BasketOfferRef / BasketItemSummary / StoreBasketTotal / BasketResponse: Typed basket output models.
# validate_basket_items: Enforce 2..15 distinct non-blank item queries (2..200 chars each).
# parse_basket_concurrency: Parse COMPARE_BASKET_CONCURRENCY bounded to 1..5 (default 3).
# _at_basket_time: Reassess the full evidence at one decision instant without repeating any source or card call.
# _BasketStock: Enforce verified sale counts per checkout, including aliases of one listing.
# _line_quotes / line_cards: Rank whole purchases for both the optional card shortlist and final selection.
# _store_best_comparable_offers: Explain a pack shortage only if the evidence is still fresh at basket time.
# aggregate_basket: Storefront totals and pickup restrictions, coverage ranking, split selection and compatible savings.
# prepare_basket / basket_source: Validate explicit plans and gate both searches and requested cards per shop.
# _BasketSources: Keep every in-flight refusal for one source-specific recovery notice.
# fit_basket_response: Bound BasketResponse JSON under ANSWER_CHAR_LIMIT without corrupting totals.
# run_compare_basket: Bound per-item concurrency, aggregate results and summarize source-specific recovery once.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime

from mcp_core.errors import ChallengeRequiredError
from mcp_core.grocery_location import LocationEvidence
from mcp_core.sources import BY_NAME, CATEGORY_PRESETS
from mcp_core.tracing import span
from pydantic import BaseModel, Field, PrivateAttr, field_validator

from compare_connector import shopping
from compare_connector.basket_lines import (
    BasketItems,
    BasketLine,
    BasketPlan,
    PackShortage,
    Purchase,
    StockUse,
    assess_line,
)
from compare_connector.checkout_context import CheckoutReport
from compare_connector.decide import ANSWER_CHAR_LIMIT, basket_candidates, comparable_offers, comparable_price_floor
from compare_connector.delivery import _requires_pickup
from compare_connector.freshness import FreshnessPolicy, assess_freshness, needs_confirmation, needs_cooldown
from compare_connector.grocery_location import basket_locations
from compare_connector.grocery_pricing import _available
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.offer_flow import _OBSERVATION_ONLY, eligible_offer
from compare_connector.promotion_rules import OfferPromotion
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
    store_key: str = Field(default="", description="Storefront id within this source, when known.")
    freshness: OfferFreshness | None = Field(
        default=None, description="Separate evidence for price, stock and identity."
    )
    promotions: tuple[OfferPromotion, ...] = Field(default=(), exclude=True, repr=False)
    category: str = Field(default="", exclude=True)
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
    brand: str = Field(default="", description="Brand when reported by the source.")
    purchase: Purchase | None = Field(default=None, description="Quantity-aware checkout quote, not the shelf price.")

    @property
    def checkout_rub(self) -> float | None:
        return self.purchase.line_total_rub if self.purchase is not None else self.price_rub

    @field_validator("price_rub", "unit_price_rub", "package_quantity", mode="before")
    @classmethod
    def _check_positive(cls, value: object) -> object:
        return _positive_finite(value)


class BasketItemSummary(BaseModel):
    """Comparable pricing summary for one item in the shopping basket."""

    query: str = Field(default="", description="Normalized item query.")
    best_offer: BasketOfferRef | None = Field(
        default=None,
        description="Best comparable offer for this line across the selected stores, or None.",
    )
    store_prices_rub: dict[str, float] = Field(
        default_factory=dict,
        description="Best comparable price by source for this item alone; not necessarily from the same storefront.",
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
    store_key: str = Field(default="", description="Storefront id within this source, when known.")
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
    item_offers: dict[str, BasketOfferRef] = Field(
        default_factory=dict, description="Per-line checkout choices for a quantity plan."
    )
    # A string basket exposes only the split winner, which may be a different store or even a different SKU.
    # None means no retained decision; an empty set means this store reserved no pickup-only lines.
    _legacy_pickup_items: frozenset[str] | None = PrivateAttr(default=None)

    @field_validator("total_rub", mode="before")
    @classmethod
    def _check_total(cls, value: object) -> object:
        return _positive_finite(value)


class BasketResponse(BaseModel):
    """Multi-item basket comparison: single-store totals vs optimal split-store basket."""

    locations: dict[str, LocationEvidence] = Field(
        default_factory=dict,
        description="Observed grocery location evidence by source. Unknown is not confirmed delivery.",
    )
    checkout: CheckoutReport | None = Field(
        default=None, description="Optional eligibility and full purchase report, separate from standard goods totals."
    )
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
def validate_basket_items(items: Sequence[object]) -> list[str]:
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


def prepare_basket(
    items: BasketItems | BasketPlan,
    sources: list[str] | None,
    sort_by: SortBy,
    use_online_tiers: bool,
) -> tuple[list[str], BasketPlan | None, list[str] | None]:
    """Preserve the legacy string domain. Quantity plans must be explicit on every line."""
    if isinstance(items, list) and all(isinstance(item, str) for item in items):
        if use_online_tiers:
            raise ValueError("use_online_tiers requires quantity lines")
        return validate_basket_items(items), None, sources
    if sort_by != "price":
        raise ValueError("quantity plans rank by checkout total; use sort_by=price")
    if sources is None:
        sources = ["@grocery"]
    if not sources or any(s not in (*CATEGORY_PRESETS["grocery"], "@grocery") for s in sources):
        raise ValueError("quantity plans require @grocery or grocery sources")
    try:
        plan = (
            items
            if isinstance(items, BasketPlan)
            else BasketPlan.model_validate({"items": items, "use_online_tiers": use_online_tiers})
        )
    except ValueError as exc:
        raise ValueError("expected all strings or all {query, quantity, unit} grocery lines") from exc
    return validate_basket_items([line.query for line in plan.items]), plan, sources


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


def _offer_ref(offer: MarketOffer, purchase: Purchase | None = None) -> BasketOfferRef:
    return BasketOfferRef(
        source=offer.source,
        store_key=offer.store_key,
        freshness=offer.freshness,
        promotions=offer.promotions,
        category=offer.sale_terms.category,
        product_id=offer.product_id,
        variant_id=offer.variant_id,
        title=offer.title,
        brand=offer.brand,
        purchase=purchase,
        price_rub=offer.price_rub,
        unit_price_rub=offer.unit_price_rub,
        unit_price_unit=offer.unit_price_unit,
        package_quantity=None if purchase and purchase.basis == "weight_step" else offer.package_quantity,
        in_stock=offer.in_stock,
        url=offer.url,
    )


# A source can serve several storefronts, even under the same chain name. Never discard a more expensive
# branch before checking coverage: it may be the only one able to supply the entire order.
_Store = tuple[str, str]  # (source, source-local storefront id)


def _split_only(offer: BasketOfferRef, reply: CompareResponse, *, allow_source_estimate: bool) -> bool:
    """Require a physical point for all native grocery quotes, never assume one from a chain name."""
    if offer.store_key or offer.source not in CATEGORY_PRESETS["grocery"]:
        return False
    # Legacy fixed-selector adapters can estimate goods for both single listings and quantity plans.
    # The key stays empty: neither the estimate nor the selector establishes a physical checkout.
    return not (
        allow_source_estimate
        and any(
            row.source == offer.source
            and row.location is not None
            and row.location.origin == "connector"
            and row.location.capability in ("store_id", "store_code")
            and row.location.reason == "no_source_evidence"
            for row in reply.source_outcomes
        )
    )


class _BasketStock(StockUse):
    """Strict card stock confirms one unit, not an unlimited supply or a numeric balance."""

    def __init__(self, strict: bool) -> None:
        super().__init__()
        self.missing_count = False
        self._reports: dict[tuple[str, str, str, str], list[int | None]] | None = {} if strict else None

    def reserve(self, offer: MarketOffer, cost: Purchase | None = None) -> bool:
        if self._reports is None:
            if cost is None and (not offer.freshness or offer.freshness.verification_status != "card_verified"):
                return True  # Preserve legacy string comparisons without a card check.
            return super().reserve(offer, cost)

        key = (offer.source, offer.store_key, offer.product_id, offer.variant_id)
        prior = self._reports.setdefault(key, [])
        available = cost.available_sale_units if cost else _available(offer)
        needs_count = bool(prior) or (cost is not None and cost.sale_units > 1)
        if needs_count and (available is None or None in prior):
            self.missing_count = True
            return False
        if not super().reserve(offer, cost):
            return False
        prior.append(available)
        return True


def _line_quotes(
    query: str, offers: list[MarketOffer], line: BasketLine, *, in_stock_only: bool, use_online_tiers: bool
) -> tuple[list[tuple[Purchase, MarketOffer]], bool, PackShortage | None]:
    """Rank the full comparable pool by purchasable amounts before any freshness cut or stock reservation."""
    candidates = basket_candidates(query, offers, in_stock_only=in_stock_only)
    shortage = None
    quotes = []
    for offer in candidates:
        result = assess_line(line, offer, use_online_tiers=use_online_tiers)
        if isinstance(result, Purchase):
            quotes.append((result, offer))
        elif isinstance(result, PackShortage) and len(candidates) == 1:
            # A rejected line has no amount to compare against competing quotes or their outlier floor.
            shortage = result
    quotes.sort(key=lambda pair: (pair[0].line_total_rub, len(pair[0].substitutions), pair[0].surplus))
    floor = comparable_price_floor([cost.line_total_rub for cost, _ in quotes])
    kept = [pair for pair in quotes if pair[0].line_total_rub >= floor]
    return kept, len(kept) < len(quotes), shortage


def line_cards(plan: BasketPlan, query: str, in_stock_only: bool, offers: list[MarketOffer]) -> list[MarketOffer]:
    """Keep original rows for verification. The validated basket has one line per distinct query."""
    line = next(item for item in plan.items if item.query == query)
    quotes, _, _ = _line_quotes(
        query, offers, line, in_stock_only=in_stock_only, use_online_tiers=plan.use_online_tiers
    )
    return [offer for _, offer in quotes]


def _store_best_comparable_offers(
    query: str,
    response: CompareResponse,
    *,
    in_stock_only: bool,
    sort_by: SortBy,
    quantity_line: tuple[BasketLine, bool, datetime | None] | None,
    single_stock: _BasketStock,
    split_stock: _BasketStock,
    freshness: FreshnessPolicy | None,
) -> tuple[dict[_Store, BasketOfferRef], BasketOfferRef | None, list[str]]:
    """Store and split checkouts have independent stock. Never price the same supply twice."""

    def eligible(offer: MarketOffer) -> bool:
        return freshness is None or eligible_offer(offer, freshness, in_stock_only=in_stock_only)

    # A stale competitor is still evidence for the unit family and the outlier floor. Filter only
    # after computing those guards on all comparable prices, before reserving any inventory.
    per_store: dict[_Store, BasketOfferRef] = {}
    if quantity_line is not None:
        line, use_online_tiers, shortage_at = quantity_line
        quotes, skipped, shortage = _line_quotes(
            query, response.offers, line, in_stock_only=in_stock_only, use_online_tiers=use_online_tiers
        )
        # Warnings about the sticker winner can contradict the chosen amount-based offer.
        notes = [n for n in response.warnings if not n.startswith(("price_outlier:", "comparable_price:"))]
        if skipped:
            notes.insert(0, "line_outlier: skipped checkout amounts below a quarter of the comparable median")
        if shortage is not None:
            row = shortage.offer
            if (
                row.source in response.sources_ok
                and row.store_key.strip()
                and row.in_stock is True
                and row.freshness is not None
                and row.freshness.status == "fresh"
                and eligible(row)
                and (shortage_at is None or assess_freshness(row, _OBSERVATION_ONLY, now=shortage_at).status == "fresh")
            ):
                notes.append(
                    f"stock_shortage: one offer needs {shortage.needed} packs; reported limit: {shortage.available}"
                )
        best = None
        for cost, offer in quotes:
            if not eligible(offer):
                continue
            key = (offer.source, offer.store_key)
            if key not in per_store and single_stock.reserve(offer, cost):
                per_store[key] = _offer_ref(offer, cost)
            if best is None and split_stock.reserve(offer, cost):
                best = _offer_ref(offer, cost)
        return per_store, best, notes[:3]

    rank_query = response.query if freshness is not None and response.query else query
    comparable = comparable_offers(rank_query, response.offers, in_stock_only=in_stock_only, sort_by=sort_by)
    winner = response.cheapest_comparable if freshness is None else None
    if winner is not None:
        comparable.append(winner)
    for offer in comparable:
        if not eligible(offer):
            continue
        key = (offer.source, offer.store_key)
        if (
            offer.source
            and key not in per_store
            and offer.price_rub is not None
            and math.isfinite(offer.price_rub)
            and offer.price_rub > 0
            and single_stock.reserve(offer)
        ):
            per_store[key] = _offer_ref(offer)
        if freshness is not None and winner is None and split_stock.reserve(offer):
            winner = offer
    ref = _offer_ref(winner) if winner is not None and winner.price_rub is not None else None
    return per_store, ref, list(response.warnings[:3])


def _same_pack_spec(left: BasketOfferRef, right: BasketOfferRef) -> bool:
    if left.unit_price_unit is None and right.unit_price_unit is None:
        return True
    if left.unit_price_unit != right.unit_price_unit:
        return False
    if left.package_quantity is None or right.package_quantity is None:
        return left.package_quantity is None and right.package_quantity is None
    return math.isclose(left.package_quantity, right.package_quantity, rel_tol=1e-3, abs_tol=1e-6)


def _compute_split_savings(
    *,
    best_single: StoreBasketTotal | None,
    split_complete: bool,
    split_total: float | None,
    summaries: Sequence[BasketItemSummary],
    store_item_offers: dict[_Store, dict[str, BasketOfferRef]],
    sort_by: SortBy,
) -> tuple[float | None, str | None]:
    if best_single is None or best_single.total_rub is None or not split_complete or split_total is None:
        return None, None
    if sort_by == "unit_price":
        single_offers = store_item_offers.get((best_single.source, best_single.store_key), {})
        mismatched = [
            summary.query
            for summary in summaries
            if summary.best_offer is not None
            and summary.query in single_offers
            and not _same_pack_spec(single_offers[summary.query], summary.best_offer)
        ]
        if mismatched:
            return (
                None,
                "unit_price_pack_mismatch: sort_by='unit_price' selected different package sizes across stores "
                f"({', '.join(mismatched[:5])}); single-store and split checkout totals are not directly comparable "
                "and split_savings_rub is null",
            )
    delta = round(best_single.total_rub - split_total, 2)
    if delta < 0:
        if sort_by == "unit_price":
            return (
                None,
                "unit_price_pack_mismatch: split basket checkout total exceeds best_single_store_total_rub under "
                "sort_by='unit_price'; checkout totals are not directly comparable and split_savings_rub is null",
            )
        return (
            None,
            "split_savings_unavailable: split basket checkout total exceeds best_single_store_total_rub; "
            "split_savings_rub is null",
        )
    return delta, None


def _plan_notes(
    choices: dict[_Store, dict[str, BasketOfferRef]],
    summaries: list[BasketItemSummary],
    single: _BasketStock,
    split: _BasketStock,
) -> list[str]:
    notes = []
    selected = [offer for items in choices.values() for offer in items.values()]
    selected.extend(s.best_offer for s in summaries if s.best_offer is not None)
    if single.missing_count or split.missing_count:
        notes.append("stock_unknown: skipped additional units without a verified stock count for the same listing")
    if single.conflict or split.conflict:
        notes.append("stock_conflict: allocated shared stock in input order; combine overlapping queries to reprice")
    if any(offer.purchase and offer.purchase.estimated for offer in selected):
        notes.append("estimated_weight: variable-weight quantities and totals are estimates, not final checkout quotes")
    if any(
        o.in_stock is None or (o.purchase and o.purchase.sale_units > 1 and o.purchase.available_sale_units is None)
        for o in selected
    ):
        notes.append("stock_unknown: not all quantities are confirmed in stock; check before buying")
    if any(offer.purchase and offer.purchase.substitutions for offer in selected):
        notes.append("substitution: some selected items miss a soft preference; see purchase.substitutions")
    return notes


# START_CONTRACT: aggregate_basket
# PURPOSE: R-COMPARE-BASKET: compute single-store and split options; spend shared SKU stock in plan input order.
# INPUTS: Queries, aligned full responses, sources, optional plan and policy; shortage_at for no-policy notes only.
# OUTPUTS: BasketResponse with full-coverage stores ranked first, split_basket_total_rub and split_savings_rub (None without full store or on pack-size mismatch).
# SIDE_EFFECTS: None; zero I/O, never substitutes 0 for missing items.
def aggregate_basket(
    items: Sequence[str],
    responses: Sequence[CompareResponse],
    *,
    sources_queried: Sequence[str],
    in_stock_only: bool = False,
    sort_by: SortBy = "price",
    server_version: str = "",
    plan: BasketPlan | None = None,
    freshness: FreshnessPolicy | None = None,
    shortage_at: datetime | None = None,
) -> BasketResponse:
    """Compute coverage and totals with independent stock allocation for store and split scenarios."""
    ordered_sources = list(dict.fromkeys(sources_queried))
    summaries: list[BasketItemSummary] = []
    store_item_offers: dict[_Store, dict[str, BasketOfferRef]] = {}
    unknown_store = False
    partial_items: list[str] = []
    strict = in_stock_only and freshness is not None and freshness.verify_before_recommendation
    single_stock, split_stock = _BasketStock(strict), _BasketStock(strict)
    for index, (query, response) in enumerate(zip(items, responses, strict=True)):
        per_store_offers, best_ref, notes = _store_best_comparable_offers(
            query,
            response,
            in_stock_only=in_stock_only,
            sort_by=sort_by,
            quantity_line=(plan.items[index], plan.use_online_tiers, shortage_at) if plan else None,
            single_stock=single_stock,
            split_stock=split_stock,
            freshness=freshness,
        )
        per_store_prices: dict[str, float] = {}
        for store, offer in per_store_offers.items():
            if offer.checkout_rub is not None:
                per_store_prices.setdefault(offer.source, offer.checkout_rub)
            if _split_only(offer, response, allow_source_estimate=freshness is None):
                unknown_store = True
                continue
            store_item_offers.setdefault(store, {})[query] = offer
        failed = [outcome.source for outcome in response.source_outcomes if outcome.status != "ok"]
        if not response.complete:
            partial_items.append(query)
        summaries.append(
            BasketItemSummary(
                query=query,
                best_offer=best_ref,
                store_prices_rub=per_store_prices,
                complete=response.complete,
                sources_failed=failed,
                warnings=notes,
            )
        )

    store_totals: list[StoreBasketTotal] = []
    covered_sources = {source for source, _ in store_item_offers}
    for source in ordered_sources:
        if source not in covered_sources:
            store_item_offers[(source, "")] = {}
    for (source, store_key), offers_map in store_item_offers.items():
        prices = {q: offer.checkout_rub for q, offer in offers_map.items() if offer.checkout_rub is not None}
        matched = [query for query in items if query in prices]
        missing = [query for query in items if query not in prices]
        raw_total = sum(prices[query] for query in matched) if matched else None
        total = round(raw_total, 2) if raw_total is not None and math.isfinite(raw_total) and raw_total > 0 else None
        row = StoreBasketTotal(
            source=source,
            store_key=store_key,
            complete_coverage=(len(missing) == 0 and len(matched) == len(items)),
            matched_items=matched,
            missing_items=missing,
            total_rub=total,
            item_prices_rub={query: prices[query] for query in matched},
            item_offers=offers_map if plan else {},
        )
        if plan is None:
            row._legacy_pickup_items = frozenset(q for q, ref in offers_map.items() if _requires_pickup(ref))
        store_totals.append(row)

    # Full-coverage stores rank first by lowest total_rub; partial stores rank by most matched items then lowest total_rub.
    store_totals.sort(
        key=lambda row: (
            0 if row.complete_coverage else 1,
            -len(row.matched_items),
            row.total_rub if row.total_rub is not None else float("inf"),
            row.source,
            row.store_key,
        )
    )

    split_prices: list[float] = []
    split_missing: list[str] = []
    for summary in summaries:
        if summary.best_offer is not None and summary.best_offer.checkout_rub is not None:
            split_prices.append(summary.best_offer.checkout_rub)
        else:
            split_missing.append(summary.query)

    split_complete = len(split_missing) == 0 and len(split_prices) == len(items)
    raw_split = sum(split_prices) if split_prices else None
    split_total = round(raw_split, 2) if raw_split is not None and math.isfinite(raw_split) and raw_split > 0 else None

    full_stores = [row for row in store_totals if row.complete_coverage and row.total_rub is not None]
    best_single: StoreBasketTotal | None = full_stores[0] if full_stores else None
    best_single_source = best_single.source if best_single is not None else None
    best_single_total = best_single.total_rub if best_single is not None else None

    split_savings, savings_warning = _compute_split_savings(
        best_single=best_single,
        split_complete=split_complete,
        split_total=split_total,
        summaries=summaries,
        store_item_offers=store_item_offers,
        sort_by=sort_by,
    )
    warnings = _plan_notes(store_item_offers, summaries, single_stock, split_stock) if plan or strict else []
    if unknown_store:
        warnings.append("store_unknown: grocery offers without a confirmed store count only toward the split basket")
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
    if savings_warning is not None:
        warnings.append(savings_warning)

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


def _with_trim_note(current: BasketResponse, trim_notes: Sequence[str], limit: int) -> BasketResponse:
    if not trim_notes:
        return current
    note = f"info:basket_trimmed: {', '.join(trim_notes)} to stay under {limit} characters"
    return current.model_copy(update={"warnings": [*current.warnings, note]})


def fit_basket_response(response: BasketResponse, limit: int = ANSWER_CHAR_LIMIT) -> BasketResponse:
    """Keep BasketResponse within ``limit`` JSON characters without altering numeric totals or slicing URLs/titles."""
    if _basket_json_size(response) <= limit:
        return response

    trim_notes: list[str] = []
    current = response

    def _fits(cand: BasketResponse, notes: Sequence[str]) -> tuple[bool, BasketResponse]:
        annotated = _with_trim_note(cand, notes, limit)
        return _basket_json_size(annotated) <= limit, annotated

    # Omit repeated per-store details before sacrificing the actual selected split lines.
    if any(row.item_offers for row in current.single_store_totals):
        rows = [row.model_copy(update={"item_offers": {}}) for row in current.single_store_totals]
        current = current.model_copy(update={"single_store_totals": rows})
        trim_notes.append("per-store item_offers omitted")
        ok, annotated = _fits(current, trim_notes)
        if ok:
            return annotated

    # Stage 1: drop per-item warning copies (top-level warnings stay).
    if any(item.warnings for item in current.items):
        current = current.model_copy(
            update={"items": [item.model_copy(update={"warnings": []}) for item in current.items]}
        )
        trim_notes.append("per-item warnings omitted")
        ok, annotated = _fits(current, trim_notes)
        if ok:
            return annotated

    # Stage 2: drop duplicated per-item price maps inside single_store_totals (totals/matched/missing stay intact).
    if any(row.item_prices_rub for row in current.single_store_totals):
        current = current.model_copy(
            update={
                "single_store_totals": [
                    row.model_copy(update={"item_prices_rub": {}}) for row in current.single_store_totals
                ]
            }
        )
        trim_notes.append("per-store item_prices_rub omitted")
        ok, annotated = _fits(current, trim_notes)
        if ok:
            return annotated

    # Stage 3: drop store_prices_rub on items if still huge.
    if any(item.store_prices_rub for item in current.items):
        current = current.model_copy(
            update={"items": [item.model_copy(update={"store_prices_rub": {}}) for item in current.items]}
        )
        trim_notes.append("per-item store_prices_rub omitted")
        ok, annotated = _fits(current, trim_notes)
        if ok:
            return annotated

    # Stage 4: drop lowest-ranked store rows from the tail while preserving best_single_store (index 0).
    totals = list(current.single_store_totals)
    omitted_stores = 0
    while len(totals) > 1:
        extra = [f"{omitted_stores} trailing store row(s) omitted"] if omitted_stores else []
        ok, annotated = _fits(current.model_copy(update={"single_store_totals": totals}), [*trim_notes, *extra])
        if ok:
            return annotated
        totals.pop()
        omitted_stores += 1
    if omitted_stores:
        current = current.model_copy(update={"single_store_totals": totals})
        trim_notes.append(f"{omitted_stores} trailing store row(s) omitted")
        ok, annotated = _fits(current, trim_notes)
        if ok:
            return annotated

    # Keep coverage, stock and estimate warnings: removing a caveat can change what a total promises.
    # Even the first offer can contain an unbounded title or URL; omit whole rows, never truncate URLs.
    items_list = list(current.items)
    omitted_items = 0
    while items_list:
        extra = [f"{omitted_items} trailing item row(s) omitted"] if omitted_items else []
        ok, annotated = _fits(current.model_copy(update={"items": items_list}), [*trim_notes, *extra])
        if ok:
            return annotated
        items_list.pop()
        omitted_items += 1
    if omitted_items:
        current = current.model_copy(update={"items": items_list})
        trim_notes.append(f"{omitted_items} trailing item row(s) omitted")

    return _with_trim_note(current, trim_notes, limit)


# END_BLOCK_PURE_VALIDATION_AND_AGGREGATION


# START_BLOCK_ASYNC_RUNNER


class _BasketSources:
    _RETRY_FOOTER = " Then call this tool again after the user confirms it is done."

    def __init__(self) -> None:
        self.paused: dict[str, list[SourceOutcome]] = {}
        self.shops: dict[str, asyncio.Lock] = {}

    def _human_step(self, challenge: SourceOutcome, *, timed: bool) -> str:
        step = challenge.user_action or ""
        if timed and step.endswith(self._RETRY_FOOTER):
            # Only omit the built-in retry advice. A custom action can share both its command
            # and its last sentence. Compare the whole source-specific or provider-free default.
            for provider in (challenge.source, None):
                standard = ChallengeRequiredError(
                    "",
                    provider=provider,
                    handoff_id=challenge.handoff_id,
                    handoff_expires_at=challenge.handoff_expires_at,
                )
                if step == standard.to_dict()["user_action"]:
                    return step.removesuffix(self._RETRY_FOOTER)
        return step

    def notice(self, name: str) -> str:
        pauses = self.paused[name]
        source = BY_NAME.get(name)
        retryable = all(
            p.retryable and (p.error_code != "rate_limited" or source is None or source.retry_rate_limit)
            for p in pauses
        )
        challenges = [p for p in pauses if needs_confirmation(p)]
        timers = [p for p in pauses if needs_cooldown(p)]
        # A timer by itself cannot authorize a retry past another outstanding restriction.
        timed_retry = retryable and len(timers) == 1 and not challenges
        delays = set()
        for pause in timers:
            delay = pause.retry_after_s
            if delay is None:
                advice = "delay unknown"
            elif delay == 0:
                advice = "reported delay 0s"
            else:
                instruction = "retry after" if timed_retry else "minimum wait"
                advice = f"{instruction} {str(delay).removesuffix('.0')}s"
            delays.add(f"({pause.error_code}): {advice}")

        parts = sorted(delays)
        if not retryable:
            parts.append("do not retry")
        if challenges:
            actions = set()
            for challenge in challenges:
                step = self._human_step(challenge, timed=bool(timers))
                kind = challenge.challenge_type or "verification"
                actions.add(f"({kind}): {step}" if step else f"({kind})")
            parts.append("user confirmation required " + ", ".join(sorted(actions)))
        return f"{name} " + ", ".join(parts)


_basket_sources: ContextVar[_BasketSources | None] = ContextVar("basket_sources", default=None)


# START_CONTRACT: basket_source
# PURPOSE: Check queued searches and cards against the first challenge or cooldown before any connector or cache read.
# INPUTS: Source name, one lazy read, and an empty list (search) or None (card) for a skipped call.
# OUTPUTS: The actual reply or the recorded interruption without new evidence.
# SIDE_EFFECTS: Record every actual interruption before releasing any shop lock. Cancellation releases the lock.
# END_CONTRACT: basket_source
async def basket_source[T](
    name: str, run: Callable[[], Awaitable[tuple[SourceOutcome, T]]], *, skipped: T
) -> tuple[SourceOutcome, T]:
    state = _basket_sources.get()
    if state is None:
        return await run()
    gate = state.shops.setdefault(name, asyncio.Lock()) if name in CATEGORY_PRESETS["grocery"] else nullcontext()
    async with gate:
        if name in state.paused:
            pause = state.paused[name][0].model_copy(update={"elapsed_ms": 0, "detail": "paused for this basket"})
            # Keep the original recovery evidence without counting this skipped call as a second refusal.
            pause._dispatch_skipped = True
            return pause, skipped
        result = await run()
        outcome = result[0]
        if needs_confirmation(outcome) or needs_cooldown(outcome):
            # Non-grocery lines may already be in flight when the first refusal closes the gate.
            state.paused.setdefault(name, []).append(outcome)
        return result


# START_CONTRACT: _at_basket_time
# PURPOSE: R-COMPARE-BASKET.freshness: earlier lines can age while later searches and card checks run.
# INPUTS: Full per-line response, requested eligibility policy, shared UTC decision time and stock requirement.
# OUTPUTS: Updated evidence for both planners. Preserve rejected rows for comparability, not for selection.
# SIDE_EFFECTS: None. Do not re-run card verification, change quote clocks or mutate a cached offer.
def _at_basket_time(
    response: CompareResponse, policy: FreshnessPolicy, now: datetime, *, in_stock_only: bool
) -> CompareResponse:
    rows = []
    retained: dict[int, MarketOffer] = {}
    aged = 0
    for offer in response.offers:
        row = offer.model_copy(update={"freshness": assess_freshness(offer, policy, now=now)})
        rows.append(row)
        if eligible_offer(row, policy, in_stock_only=in_stock_only):
            retained[id(offer)] = row
        elif eligible_offer(offer, policy, in_stock_only=in_stock_only):
            aged += 1
    warnings = response.warnings
    if aged:
        # Prior decision notes can name a winner that is no longer eligible.
        obsolete = ("relevance:", "condition:", "price_outlier:", "comparable_price:")
        warnings = [f"freshness: {aged} offer(s) aged out while assembling the basket"]
        warnings.extend(note for note in response.warnings if not note.startswith(obsolete))
    return response.model_copy(
        update={
            "offers": rows,
            "cheapest": retained.get(id(response.cheapest)),
            "cheapest_comparable": retained.get(id(response.cheapest_comparable)),
            "warnings": warnings,
        }
    )


# END_CONTRACT: _at_basket_time


async def run_compare_basket(
    items: Sequence[str],
    price_one: Callable[[str], Awaitable[CompareResponse]],
    *,
    sources_queried: Sequence[str],
    in_stock_only: bool = False,
    sort_by: SortBy = "price",
    server_version: str = "",
    concurrency: int | None = None,
    plan: BasketPlan | None = None,
) -> BasketResponse:
    """Run per-item comparisons with bounded concurrency and return a size-bounded BasketResponse."""
    max_concurrent = (
        parse_basket_concurrency() if concurrency is None else max(1, min(MAX_BASKET_CONCURRENCY, concurrency))
    )
    semaphore = asyncio.Semaphore(max_concurrent)

    async def _run_item(item_query: str) -> CompareResponse:
        async with semaphore:
            return await price_one(item_query)

    # Child tasks inherit one request-local pause map, not the state of other callers.
    state = _BasketSources()
    token = _basket_sources.set(state)
    try:
        tasks = [asyncio.create_task(_run_item(item)) for item in items]
    finally:
        _basket_sources.reset(token)
    try:
        responses = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    settings = shopping.current()
    policy = settings.freshness
    with span("basket.optimize"):
        shortage_at = None
        if policy is not None:
            now = datetime.now(UTC)
            responses = [_at_basket_time(r, policy, now, in_stock_only=in_stock_only) for r in responses]
        elif plan is not None:
            # A cache hit may expire during a later search. Age only the note, not legacy winners or their receipts.
            shortage_at = datetime.now(UTC)
        aggregated = aggregate_basket(
            items,
            responses,
            sources_queried=sources_queried,
            in_stock_only=in_stock_only,
            sort_by=sort_by,
            server_version=server_version,
            plan=plan,
            freshness=policy,
            shortage_at=shortage_at,
        )
        aggregated.locations = basket_locations(o for reply in responses for o in reply.source_outcomes)
        if settings.checkout is not None:
            from compare_connector.checkout import plan_checkout

            aggregated.checkout = plan_checkout(
                aggregated,
                responses,
                request=settings.checkout,
                plan=plan,
                in_stock_only=in_stock_only,
                freshness=policy,
            )
        if any(not value.store_keys for value in aggregated.locations.values()):
            aggregated.warnings.append(
                "store_unconfirmed: source-level prices do not establish a shared physical branch"
            )
    if state.paused:
        reasons = "; ".join(state.notice(name) for name in sorted(state.paused))
        aggregated.warnings.append(f"source_paused: {reasons}; other results retained")
    with span("response.build"):
        return fit_basket_response(aggregated)


# END_BLOCK_ASYNC_RUNNER
