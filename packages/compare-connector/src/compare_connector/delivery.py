"""Bounded checkout comparison over one untrimmed basket, never a marketplace quote.

START_MODULE_CONTRACT
PURPOSE: Compare one to three storefront orders by full cost under explicit branch tariffs.
SCOPE: Pure planning over retained per-store line choices. Never pool branches, reprice a missing
       item at zero, mutate the item-only ranking or claim an optimum from incomplete evidence.
DEPENDS: compare_connector.basket (types only), delivery_options; Pydantic; dataclasses, itertools, typing.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.delivery; R-COMPARE-BASKET.store; R-NO-FABRICATION.
KEYWORDS: pickup only, tariff eligibility, missing charges, assigned lines.
END_MODULE_CONTRACT
START_MODULE_MAP
  DeliveryReport / DeliveryPlan / DeliveryGroup: Bounded comparison, signed deltas and order breakdown.
  _branches: Join exact source and native point; bind prices and pickup restrictions to the retained lines.
  _assignments: Enumerate whole-line assignments with an independent work budget per store count.
  _quote: Check compatible tariffs and spend for the assigned group only, never the whole basket.
  _Search: Reject incompatible assignments without ruling out an eligible alternative.
  plan_delivery: Keep the lowest delivered cost per store count and the goods-only split counterfactual.
END_MODULE_MAP
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import combinations, product
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from compare_connector.delivery_options import DeliveryOptions, DeliveryRate, Method, Provenance

if TYPE_CHECKING:
    from compare_connector.basket import BasketOfferRef, BasketResponse, StoreBasketTotal


# START_BLOCK_CHECKOUT_REPORT
class DeliveryGroup(BaseModel):
    """One branch order. Charges use the declared tariff, never a source-wide fallback."""

    source: str
    store_key: str
    lines: list[int] = Field(description="One-based positions in the original basket.")
    goods_rub: float = Field(description="Order subtotal after eligible item/group pricing, before fees.")
    method: Method | None
    time_slot: str | None
    subscription: str | None
    provenance: Provenance | Literal["unknown"] = Field(description="Declared fee evidence, not a stock guarantee.")
    min_order_rub: float | None = Field(default=None, description="Minimum for this chosen tariff, if known.")
    fee_rub: float | None = Field(description="Effective delivery or pickup fee after any free threshold.")
    service_fee_rub: float | None
    other_fee_rub: float | None
    small_order_fee_rub: float | None
    total_rub: float | None


class DeliveryPlan(BaseModel):
    """All lines exactly once. Signed savings compare to the lowest delivered single in this report."""

    groups: list[DeliveryGroup]
    goods_rub: float
    extra_rub: float | None
    total_rub: float | None
    goods_savings_rub: float | None = None
    net_savings_rub: float | None = None


class DeliveryReport(BaseModel):
    """Only the returned branch choices and declared rates are compared, not all available products."""

    complete: bool = Field(description="Coverage and search complete for this scenario; not live availability.")
    gaps: list[str] = Field(description="Data or work limits preventing a recommendation.")
    evaluated: int = Field(description="Full assignments evaluated, including rejections and unpriced orders.")
    minimum_rejections: int
    budget_rejections: int
    plans: list[DeliveryPlan] = Field(
        description="Lowest checkout found per store count plus the lowest-goods split, ranked by total then fewer orders."
    )
    unpriced: DeliveryPlan | None = Field(description="Example full assignment with unknown charges, never ranked.")
    recommendation: Literal["single", "split"] | None = Field(description="First plan only if comparable and complete.")
    explanation: str


# END_BLOCK_CHECKOUT_REPORT


# START_BLOCK_BRANCH_CHOICES
type GroupTotal = Callable[[dict[str, BasketOfferRef]], float | None]
type _Key = tuple[str, str]
_MAX_BRANCHES = 32
_MAX_TRIALS = 8192  # Per store count, including products not using every selected branch.


def _kopecks(rub: float) -> int:
    return round(rub * 100)


def _goods(value: float | None, maximum: float) -> int | None:
    # A fractional kopeck must not round up to qualify for free delivery.
    if value is None or isinstance(value, bool) or not 0 < value <= maximum or round(value, 2) != value:
        return None
    return _kopecks(value)


def _requires_pickup(offer: BasketOfferRef) -> bool:
    card = offer.freshness
    return card is not None and card.price_verified and card._card_pickup_only is True


@dataclass(slots=True)
class _Branch:
    row: StoreBasketTotal
    prices: dict[int, int]  # One-based line number -> checkout price in kopecks.
    rates: list[DeliveryRate]
    pickup_lines: set[int]
    adjusted: dict[tuple[int, ...], int | None] = field(default_factory=dict)

    def subtotal(self, lines: tuple[int, ...], queries: list[str], group_total: GroupTotal | None) -> int | None:
        if group_total is None:
            return sum(self.prices[line] for line in lines)
        # A group price is not a per-item discount. Never apportion it or reuse it across branches.
        if lines not in self.adjusted:
            offers = {queries[i - 1]: self.row.item_offers[queries[i - 1]] for i in lines}
            self.adjusted[lines] = _goods(group_total(offers), 15e12)
        return self.adjusted[lines]


def _branches(
    basket: BasketResponse, options: DeliveryOptions, queries: list[str], need_refs: bool, gaps: set[str]
) -> list[_Branch]:
    rates: dict[_Key, list[DeliveryRate]] = {}
    for rate in options.rates:
        if options.method not in ("either", rate.method) or options.time_slot != rate.time_slot:
            continue
        if rate.subscription is not None and rate.subscription not in options.subscriptions:
            continue
        rates.setdefault((rate.source, rate.store_key), []).append(rate)

    # A raw legacy string basket has branch prices but no item_offers. Quantity and promotion
    # scenarios must have the actual references; source-level store_prices_rub cannot replace them.
    rows: dict[_Key, StoreBasketTotal] = {}
    ambiguous: set[_Key] = set()
    for row in basket.single_store_totals:
        if not row.item_prices_rub:
            if row.matched_items or row.item_offers or row.complete_coverage or row.total_rub is not None:
                gaps.add("missing_prices")
            continue
        if not row.source.strip() or not row.store_key.strip() or len(row.source) > 48 or len(row.store_key) > 96:
            gaps.add("unknown_store")
            continue
        key = (row.source, row.store_key)
        if key in rows:
            gaps.add("ambiguous_store")
            ambiguous.add(key)
        else:
            rows[key] = row

    keys = sorted(rows.keys() - ambiguous, key=lambda key: (key not in rates, key))
    if len(keys) > _MAX_BRANCHES:
        gaps.add("search_limit")
    result = []
    for key in keys[:_MAX_BRANCHES]:
        row = rows[key]
        prices = {}
        pickup_lines = set()
        legacy_pickups = row._legacy_pickup_items
        for line, query in enumerate(queries, 1):
            if query not in row.item_prices_rub:
                if query in row.matched_items or query in row.item_offers:
                    gaps.add("missing_prices")
                continue
            price = row.item_prices_rub[query]
            cents = _goods(price, 1e12)
            offer = row.item_offers.get(query)
            if offer is None and (need_refs or row.item_offers):
                gaps.add("missing_offers")
                continue
            if offer is None:
                # A legacy winner can contradict its own store row, never a different point or source.
                winner = basket.items[line - 1].best_offer
                if winner is not None and (winner.source, winner.store_key) == key:
                    offer = winner
            if cents is None or (
                offer is not None
                and ((offer.source, offer.store_key) != key or offer.checkout_rub != price or offer.in_stock is False)
            ):
                gaps.add("invalid_offer")
                continue
            prices[line] = cents
            # The split winner still guards stock and price, but cannot choose the method for another reserved SKU.
            if legacy_pickups is not None:
                pickup_only = query in legacy_pickups
            else:
                pickup_only = offer is not None and _requires_pickup(offer)
            if pickup_only:
                pickup_lines.add(line)
        if prices:
            result.append(_Branch(row, prices, rates.get(key, []), pickup_lines))
    return result


def _assignments(
    rows: list[_Branch], size: int, count: int, gaps: set[str]
) -> Iterator[list[tuple[_Branch, tuple[int, ...]]]]:
    """Whole-line allocations. A greedy price pick can miss minimums and free thresholds."""
    trials = 0
    # Preserve room for priced alternatives before illustrating missing rates.
    for rated in (True, False):
        for stores in combinations(rows, count):
            if all(s.rates for s in stores) != rated:
                continue
            choices = [tuple(i for i, s in enumerate(stores) if line in s.prices) for line in range(1, size + 1)]
            if not all(choices):
                continue
            for picks in product(*choices):
                if trials == _MAX_TRIALS:
                    gaps.add("search_limit")
                    return
                trials += 1
                if len(set(picks)) != count:
                    continue  # A smaller store set already covered this assignment.
                lines: list[list[int]] = [[] for _ in stores]
                for line, index in enumerate(picks, 1):
                    lines[index].append(line)
                yield [(store, tuple(indices)) for store, indices in zip(stores, lines, strict=True)]


# END_BLOCK_BRANCH_CHOICES


# START_BLOCK_PRICING
@dataclass(slots=True)
class _Charge:
    rate: DeliveryRate | None
    fee: float | None
    small: float | None
    extra: int | None  # All fees, in kopecks; unknown is never a zero-price alternative.


def _charge(rate: DeliveryRate, subtotal: float) -> _Charge:
    fee = 0.0 if rate.free_from_rub is not None and subtotal >= rate.free_from_rub else rate.fee_rub
    small = (
        rate.small_order_fee_rub
        if rate.small_order_below_rub is not None and subtotal < rate.small_order_below_rub
        else 0.0
    )
    service, other = rate.service_fee_rub, rate.other_fee_rub
    if fee is None or small is None or service is None or other is None:
        return _Charge(rate, fee, small, None)
    return _Charge(rate, fee, small, sum(_kopecks(value) for value in (fee, service, other, small)))


def _group(branch: _Branch, lines: tuple[int, ...], goods: int, charge: _Charge) -> DeliveryGroup:
    rate = charge.rate
    return DeliveryGroup(
        source=branch.row.source,
        store_key=branch.row.store_key,
        lines=list(lines),
        goods_rub=goods / 100,
        method=rate.method if rate else None,
        time_slot=rate.time_slot if rate else None,
        subscription=rate.subscription if rate else None,
        provenance=rate.provenance if rate and charge.extra is not None else "unknown",
        min_order_rub=rate.min_order_rub if rate is not None else None,
        fee_rub=charge.fee,
        service_fee_rub=rate.service_fee_rub if rate else None,
        other_fee_rub=rate.other_fee_rub if rate else None,
        small_order_fee_rub=charge.small,
        total_rub=(goods + charge.extra) / 100 if charge.extra is not None else None,
    )


def _quote(
    branch: _Branch, lines: tuple[int, ...], goods: int, *, pickup_only: bool
) -> tuple[DeliveryGroup, DeliveryGroup | None] | None:
    """Choose the lowest independent branch charge, retaining evidence of an unpriced alternative."""
    subtotal = goods / 100
    # Only an eligible rate can reject this group on spend. A missing pickup rate is an unknown cost.
    rates = [r for r in branch.rates if not pickup_only or r.method == "pickup"]
    choices = [_charge(r, subtotal) for r in rates if subtotal >= r.min_order_rub]
    if not choices:
        if rates:
            return None  # Only a known minimum can disqualify this order.
        choices = [_Charge(None, None, None, None)]
    best = min(choices, key=lambda c: float("inf") if c.extra is None else c.extra)
    missing = next((c for c in choices if c.extra is None), None)
    alternative = _group(branch, lines, goods, missing) if missing and best.extra is not None else None
    return _group(branch, lines, goods, best), alternative


def _rank(plan: DeliveryPlan) -> tuple[float, int, float]:
    return (float("inf") if plan.total_rub is None else plan.total_rub, len(plan.groups), plan.goods_rub)


@dataclass(slots=True)
class _Search:
    gaps: set[str] = field(default_factory=set)
    evaluated: int = 0
    pickup_rejections: int = 0
    minimum_rejections: int = 0
    budget_rejections: int = 0
    by_count: dict[int, DeliveryPlan] = field(default_factory=dict)
    goods_split: DeliveryPlan | None = None
    unpriced: DeliveryPlan | None = None

    @property
    def coverage_gaps(self) -> set[str]:
        # A known method conflict cannot undercut another SKU that can actually be delivered.
        if self.evaluated and self.pickup_rejections == self.evaluated:
            return self.gaps | {"pickup_only"}
        return self.gaps

    def consider(
        self,
        assignment: list[tuple[_Branch, tuple[int, ...]]],
        queries: list[str],
        group_total: GroupTotal | None,
        options: DeliveryOptions,
    ) -> None:
        self.evaluated += 1
        groups = []
        example = []
        goods = 0
        for branch, lines in assignment:
            pickup_only = not branch.pickup_lines.isdisjoint(lines)
            if pickup_only and options.method == "delivery":
                self.pickup_rejections += 1
                return
            subtotal = branch.subtotal(lines, queries, group_total)
            if subtotal is None:
                self.gaps.add("unknown_subtotal")
                return
            quote = _quote(branch, lines, subtotal, pickup_only=pickup_only)
            if quote is None:
                self.minimum_rejections += 1
                return
            group, unknown = quote
            groups.append(group)
            example.append(unknown or group)
            goods += subtotal

        # Missing fees matter only on full assignments not already ruled out by a branch minimum.
        if any(g.total_rub is None for g in example):
            self.gaps.add("unknown_fee")
            if self.unpriced is None or goods / 100 < self.unpriced.goods_rub:
                self.unpriced = DeliveryPlan(groups=example, goods_rub=goods / 100, extra_rub=None, total_rub=None)
        totals = [_kopecks(g.total_rub) for g in groups if g.total_rub is not None]
        count = len(groups)
        if len(totals) != count:
            return
        total = sum(totals)
        extra = (total - goods) / 100
        cap = options.max_extra_rub
        if cap is not None and extra > cap:
            self.budget_rejections += 1
            return
        plan = DeliveryPlan(groups=groups, goods_rub=goods / 100, extra_rub=extra, total_rub=total / 100)
        if count not in self.by_count or _rank(plan) < _rank(self.by_count[count]):
            self.by_count[count] = plan
        split = self.goods_split
        if count > 1 and (split is None or (plan.goods_rub, _rank(plan)) < (split.goods_rub, _rank(split))):
            self.goods_split = plan

    def report(self) -> DeliveryReport:
        plans = list(self.by_count.values())
        if self.goods_split is not None and self.goods_split not in plans:
            plans.append(self.goods_split)
        plans.sort(key=_rank)
        single = self.by_count.get(1)
        if single is not None and single.total_rub is not None:
            for plan in plans:
                if plan is not single and plan.total_rub is not None:
                    plan.goods_savings_rub = (_kopecks(single.goods_rub) - _kopecks(plan.goods_rub)) / 100
                    plan.net_savings_rub = (_kopecks(single.total_rub) - _kopecks(plan.total_rub)) / 100

        recommendation: Literal["single", "split"] | None = None
        gaps = self.coverage_gaps
        if gaps:
            explanation = "Incomplete checkout comparison; only fully priced assignments are ranked. See gaps."
        elif not plans:
            explanation = "No full assignment meets the store count, order minimums and total fee cap."
        elif single is None:
            explanation = "No eligible single order to compare with; split savings cannot be established."
        elif plans[0] is single:
            recommendation = "single"
            explanation = "At the declared rates, no eligible split estimate costs less after fees."
        else:
            recommendation = "split"
            explanation = "The first split costs less after fees than the lowest eligible one-store estimate."
        return DeliveryReport(
            complete=not gaps,
            gaps=sorted(gaps),
            evaluated=self.evaluated,
            minimum_rejections=self.minimum_rejections,
            budget_rejections=self.budget_rejections,
            plans=plans,
            unpriced=self.unpriced,
            recommendation=recommendation,
            explanation=explanation,
        )


# END_BLOCK_PRICING


# START_CONTRACT: plan_delivery
# PURPOSE: R-COMPARE-BASKET.delivery: compare full checkout assignments, preserving incomplete evidence.
# INPUTS: Raw BasketResponse before fit, validated options and optional pure group pricing in RUB.
# OUTPUTS: A bounded ranked shortlist, one unpriced example and an explicit completeness verdict.
# SIDE_EFFECTS: None; group subtotal caches live for this call only, not on the basket.
def plan_delivery(
    basket: BasketResponse, options: DeliveryOptions, *, group_total: GroupTotal | None = None
) -> DeliveryReport:
    """Price per-branch line subsets. Return kopeck-exact RUB or None from the independent order callback."""
    search = _Search()
    gaps = search.gaps
    queries = [item.query for item in basket.items]
    if not 2 <= len(queries) <= 15 or len({q.casefold() for q in queries}) != len(queries):
        gaps.add("invalid_items")
    if any(w.startswith("info:basket_trimmed:") for w in basket.warnings):
        gaps.add("trimmed_basket")
    if basket.sort_by != "price":
        gaps.add("incomparable_units")
    if gaps:
        return search.report()

    if not basket.complete or any(not item.complete or item.sources_failed for item in basket.items):
        gaps.add("partial_sources")
    if not basket.split_complete or basket.split_missing_items:
        gaps.add("incomplete_items")
    if any(w.startswith("store_unknown:") for w in basket.warnings):
        gaps.add("unknown_store")
    if any(w.startswith("stock_conflict:") for w in basket.warnings):
        gaps.add("stock_conflict")
    if any(w.startswith("info:offers_omitted") for item in basket.items for w in item.warnings):
        gaps.add("offers_omitted")
    need_refs = group_total is not None or any(i.best_offer and i.best_offer.purchase for i in basket.items)
    rows = _branches(basket, options, queries, need_refs, gaps)
    for count in range(1, min(options.max_stores, len(rows), len(queries)) + 1):
        for assignment in _assignments(rows, len(queries), count, gaps):
            search.consider(assignment, queries, group_total, options)
    return search.report()


# END_CONTRACT: plan_delivery
