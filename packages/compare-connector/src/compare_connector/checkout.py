"""Checkout alternatives over retained offers, never a mutation of the ordinary comparison.

START_MODULE_CONTRACT
PURPOSE: Compare like-for-like merchandise and full charged alternatives while retaining SKU and point identity.
SCOPE: Pure, request-local and bounded; price existing evidence only, never request or infer terms.
DEPENDS: basket (lazy), basket_lines, basket_promotions, checkout_context, decide, delivery, delivery_options,
         freshness, grocery_pricing, models_output, promotion_rules, query_norm, mcp_core.redact; dataclasses, itertools, math.
LINKS: M-COMPARE-CHECKOUT; M-COMPARE-BASKET; R-COMPARE-CHECKOUT.shelf; R-COMPARE-COMPARABLE-OUTLIER;
       R-COMPARE-CHECKOUT.basket; R-COMPARE-CHECKOUT.delivery; R-COMPARE-CHECKOUT.budget;
       R-COMPARE-BASKET.store; R-COMPARE-BASKET.delivery; R-NO-FABRICATION.
KEYWORDS: conflicting pack size, storefront, merchandise minima, sold-out price.
END_MODULE_CONTRACT
START_MODULE_MAP
  _reported: Bound the evidence and record coverage gaps without filtering stock.
  personalized_shelf: Apply the ordinary outlier check before excluding unavailable offers from both ranks.
  _Pick.detail: Bind the receipt to the selected SKU without reviving a disputed measurement.
  _line_options / _catalog: Keep SKU alternatives until whole-pack, stock, store and fee checks.
  _Quotes: Price one distinct group once through the shared promotion engine.
  _Scenario: Apply pickup restrictions to the actual SKU assignment in both standard and buyer delivery searches.
  plan_checkout: Bounded storefront and split search; conditional explanations beside untouched ordinary totals.
END_MODULE_MAP
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import product
from math import prod
from typing import TYPE_CHECKING

from mcp_core.redact import redact_url

from compare_connector import delivery
from compare_connector.basket_lines import BasketPlan, Purchase, _size
from compare_connector.basket_promotions import CheckoutChoice, checkout_choices
from compare_connector.checkout_context import (
    CheckoutLine,
    CheckoutOrder,
    CheckoutReport,
    CheckoutRequest,
    ShelfOffer,
    ShelfReport,
    StoreCheckout,
    fit_checkout,
    fit_shelf,
)
from compare_connector.decide import ANSWER_CHAR_LIMIT, basket_candidates, comparable_offers, comparable_price_floor
from compare_connector.delivery_options import DeliveryOptions
from compare_connector.freshness import FreshnessPolicy
from compare_connector.grocery_pricing import _available, attached_promotions, native_promotions, price_offer
from compare_connector.offer_flow import eligible_offer
from compare_connector.promotion_rules import MAX_UNITS, ShopperProfile, kopecks
from compare_connector.query_norm import analyze_query

if TYPE_CHECKING:
    from compare_connector.basket import BasketOfferRef, BasketResponse, StoreBasketTotal
    from compare_connector.models_output import CompareResponse, MarketOffer

_MAX_ALTERNATIVES = 1024  # More than the maximum public shelf (51 sources x 20 rows).
_MAX_STORES = 32
_MAX_SINGLES = 1024
_MAX_SPLITS = 1536  # Per store count. At most 1024 + 2 x 1536 full trials.
_MAX_BUYER_TRIALS = _MAX_SINGLES + 2 * _MAX_SPLITS  # Includes different coupons on the same SKU assignment.
_MAX_QUOTES = 4096
_MAX_WORK = 65536  # Also bound the product of nested promotion choices, not just iterations.
_Key = tuple[str, str]


# START_BLOCK_ELIGIBLE_SHELF
def _reported(response: CompareResponse, gaps: set[str]) -> list[MarketOffer]:
    if not response.complete or any(o.status != "ok" for o in response.source_outcomes):
        gaps.add("partial_sources")
    if (
        response.total_offers > len(response.offers)
        or len(response.offers) > _MAX_ALTERNATIVES
        or any(w.startswith("info:offers_omitted:") for w in response.warnings)
    ):
        gaps.add("offers_omitted")
    return response.offers[:_MAX_ALTERNATIVES]


def _usable(offer: MarketOffer, in_stock_only: bool, freshness: FreshnessPolicy | None, gaps: set[str]) -> bool:
    # Apply the extra gate AFTER checking comparability and the outlier floor. Shrinking the
    # median pool to a card shortlist could otherwise promote a previously rejected price.
    evidence = offer.freshness
    rejected = evidence and (
        evidence.status == "expired"
        or evidence.card_in_stock is False
        or evidence.verification_status in ("verification_mismatch", "verification_failed")
    )
    if freshness and evidence and evidence.status == "stale":
        gaps.add("freshness_unconfirmed")
    if rejected or (freshness is not None and not eligible_offer(offer, freshness, in_stock_only=in_stock_only)):
        gaps.add("freshness_excluded")
        return False
    if offer.unconfirmed_sale_terms:
        gaps.add("sale_terms_unverified")
    if freshness and (not evidence or evidence.status != "fresh"):
        gaps.add("freshness_unconfirmed")
    if not offer.source or not offer.product_id:
        gaps.add("unknown_identity")
        return False
    return True


def _difference(standard: float | None, buyer: float | None, comparable: bool) -> float | None:
    if not comparable or standard is None or buyer is None:
        return None
    return (round(standard * 100) - round(buyer * 100)) / 100


# START_CONTRACT: personalized_shelf
# PURPOSE: Report a second ranking and buyer-specific reasons, without changing offers, winners or price_rub.
# INPUTS: Untrimmed comparable response after any requested freshness checks, explicit profile and price scope.
# OUTPUTS: Same-pool standard and buyer prices, both ranks and a bounded set of whole explanations.
# SIDE_EFFECTS: None; the profile never reaches an adapter.
def personalized_shelf(
    response: CompareResponse,
    *,
    profile: ShopperProfile,
    in_stock_only: bool = False,
    freshness: FreshnessPolicy | None = None,
    limit: int = 12000,
) -> ShelfReport:
    gaps: set[str] = set()
    candidates = _reported(response, gaps)
    rows: list[ShelfOffer] = []
    # A sold-out price can establish the ordinary outlier floor unless the caller requested stock only.
    for offer in comparable_offers(response.query, candidates, in_stock_only=in_stock_only):
        if offer.in_stock is False or not _usable(offer, in_stock_only, freshness, gaps):
            continue
        price = price_offer(offer, profile=profile)
        if price.effective_price_rub is None:
            continue
        if offer.in_stock is None:
            gaps.add("stock_unknown")
        if offer.sale_terms.basis != "pack":
            gaps.add("estimated_weight")
        rows.append(
            ShelfOffer(
                source=offer.source,
                store_key=offer.store_key,
                product_id=offer.product_id,
                variant_id=offer.variant_id,
                in_stock=offer.in_stock,
                standard_rank=len(rows) + 1,
                personalized_rank=0,
                regular_price_rub=price.regular_price_rub,
                effective_price_rub=price.effective_price_rub,
                quantity=price.quantity,
                total_rub=price.total_rub,
                savings_rub=price.savings_rub,
                applications=price.applications,
            )
        )
    standard = rows[0].regular_price_rub if rows else None
    rows.sort(key=lambda row: row.effective_price_rub or float("inf"))
    for rank, row in enumerate(rows, 1):
        row.personalized_rank = rank
    buyer = rows[0].effective_price_rub if rows else None
    if not rows:
        gaps.add("no_comparable_offer")
    delta = _difference(standard, buyer, not gaps)
    return fit_shelf(
        ShelfReport(
            complete=not gaps,
            gaps=sorted(gaps),
            standard_price_rub=standard,
            personalized_price_rub=buyer,
            savings_rub=delta if delta and delta > 0 else None,
            offers=rows,
        ),
        min(limit, ANSWER_CHAR_LIMIT),
    )


# END_CONTRACT: personalized_shelf
# END_BLOCK_ELIGIBLE_SHELF


# START_BLOCK_LINE_CHOICES
@dataclass(frozen=True, slots=True)
class _Pick:
    line: int
    index: int
    query: str
    offer: MarketOffer
    ref: BasketOfferRef
    standard: int  # kopecks, including any explicitly requested online tier
    seed: int  # a sorting hint only; never a charge or an allocated group discount
    stock_limit: int | None  # whole sale units, including for a text line with no Purchase

    @property
    def key(self) -> _Key:
        return self.ref.source, self.ref.store_key

    @property
    def tie(self) -> tuple[int, float, int]:
        quote = self.ref.purchase
        return (len(quote.substitutions), quote.surplus, self.index) if quote else (0, 0, self.index)

    def detail(self) -> CheckoutLine:
        item, quote = self.ref, self.ref.purchase
        if item.price_rub is None:
            raise ValueError("checkout lost its everyday reference price")
        quantity, unit = item.package_quantity, item.unit_price_unit
        if self.offer.sale_terms.basis == "pack":
            # _size already considered the title. A conflict still allows a pack count, not a size.
            measure = _size(self.offer)
            quantity, unit = (float(measure[1]), measure[0]) if measure else (None, None)
        return CheckoutLine(
            line=self.line,
            product_id=item.product_id,
            variant_id=item.variant_id,
            title=item.title,
            brand=item.brand,
            url=item.url if item.url.startswith(("https://", "http://")) and redact_url(item.url) == item.url else "",
            in_stock=item.in_stock,
            price_rub=item.price_rub,
            freshness=item.freshness.model_dump(mode="json") if item.freshness else None,
            package_quantity=quantity,
            unit_price_unit=unit,
            available_sale_units=self.stock_limit,
            regular_total_rub=quote.regular_total_rub if quote else item.price_rub,
            quoted_min_qty=quote.applied_min_qty if quote else None,
            sale_units=quote.sale_units if quote else 1,
            requested_quantity=quote.requested_quantity if quote else None,
            purchased_quantity=quote.purchased_quantity if quote else None,
            unit=quote.unit if quote else None,
            surplus=quote.surplus if quote else None,
            estimated=quote.estimated if quote else False,
            substitutions=quote.substitutions if quote else [],
            line_total_rub=self.standard / 100,
        )


_Catalog = dict[_Key, dict[int, list[_Pick]]]


def _align(basket: BasketResponse, responses: Sequence[CompareResponse], plan: BasketPlan | None) -> list[str]:
    queries = [row.query for row in basket.items]
    if (
        basket.sort_by != "price"
        or not 2 <= len(queries) <= 15
        or len(queries) != len(responses)
        or len({q.casefold() for q in queries}) != len(queries)
        or any(w.startswith("info:basket_trimmed:") for w in basket.warnings)
    ):
        raise ValueError("checkout needs the original untrimmed price basket and all aligned responses")
    if plan is not None and [line.query for line in plan.items] != queries:
        raise ValueError("quantity plan does not match the basket lines")
    requested = set(basket.sources_queried)
    for index, (query, response) in enumerate(zip(queries, responses, strict=True)):
        if response.query not in (query, analyze_query(query).normalized):
            raise ValueError("checkout responses do not match the requested lines")
        if requested and any(o.source and o.source not in requested for o in response.offers[:_MAX_ALTERNATIVES]):
            raise ValueError("checkout received an offer from an unrequested source")
        refs = [basket.items[index].best_offer, *(r.item_offers.get(query) for r in basket.single_store_totals)]
        for ref in refs:
            if not ref or not ref.purchase:
                continue
            if plan is None:
                raise ValueError("a quantity basket needs its original plan")
            cost, line = ref.purchase, plan.items[index]
            if (
                cost.requested_quantity != line.quantity
                or cost.unit != line.unit
                or (cost.applied_min_qty is not None and not plan.use_online_tiers)
            ):
                raise ValueError("checkout quantities or price basis do not match the basket")
    return queries


def _ref(offer: MarketOffer, purchase: Purchase | None) -> BasketOfferRef:
    from compare_connector.basket import _offer_ref

    # Preserve the exact SKU, quoted purchase and internal terms even for legacy one-pack rows.
    attached = attached_promotions(offer)
    ids = {t.promotion_id for t in attached}
    inferred = tuple(t for t in native_promotions(offer) if t.promotion_id not in ids)
    return _offer_ref(offer, purchase).model_copy(
        update={"category": offer.sale_terms.category, "promotions": (*attached, *inferred)}
    )


def _line_options(
    position: int,
    query: str,
    offers: list[MarketOffer],
    plan: BasketPlan | None,
    profile: ShopperProfile | None,
    in_stock_only: bool,
    freshness: FreshnessPolicy | None,
    gaps: set[str],
) -> Iterator[_Pick]:
    from compare_connector.basket_lines import quote_line

    rows: list[tuple[MarketOffer, Purchase | None]] = []
    floor = 0.0
    if plan is None:
        rows.extend((offer, None) for offer in comparable_offers(query, offers, in_stock_only=in_stock_only))
    else:
        line = plan.items[position - 1]
        for offer in basket_candidates(query, offers, in_stock_only=in_stock_only):
            cost = quote_line(line, offer, use_online_tiers=plan.use_online_tiers)
            if cost is not None:
                rows.append((offer, cost))
        floor = comparable_price_floor([quote.line_total_rub for _, quote in rows if quote is not None])
    for index, (offer, purchase) in enumerate(rows):
        if purchase and purchase.line_total_rub < floor:
            continue
        if not _usable(offer, in_stock_only, freshness, gaps):
            continue
        if not offer.store_key.strip() or len(offer.store_key) > 96 or len(offer.source) > 48:
            gaps.add("unknown_store")
            continue
        if not purchase and offer.sale_terms.basis != "pack":
            gaps.add("unknown_sale_unit")
            continue
        if offer.customs_duty_rub is not None or offer.landed_price_rub is not None or offer.customs_regime:
            gaps.add("cross_border")
            continue
        units = purchase.sale_units if purchase else 1
        if not 1 <= units <= MAX_UNITS:
            gaps.add("quantity_limit")
            continue
        ref = _ref(offer, purchase)
        standard = kopecks(ref.checkout_rub)
        if standard is None:
            gaps.add("invalid_price")
            continue
        stock_limit = purchase.available_sale_units if purchase else _available(offer)
        if offer.in_stock is None or (units > 1 and stock_limit is None):
            gaps.add("stock_unknown")
        if purchase and purchase.estimated:
            gaps.add("estimated_weight")
        seed = standard
        if not purchase or offer.sale_terms.basis == "pack":
            suggested = price_offer(offer, profile=profile, quantity=units)
            if suggested.total_rub is None:
                continue
            seed = min(standard, kopecks(suggested.total_rub) or standard)
        yield _Pick(position, index, query, offer, ref, standard, seed, stock_limit)


def _catalog(
    queries: list[str],
    responses: Sequence[CompareResponse],
    plan: BasketPlan | None,
    request: CheckoutRequest,
    in_stock_only: bool,
    freshness: FreshnessPolicy | None,
    gaps: set[str],
) -> _Catalog:
    choices: _Catalog = {}
    for position, (query, response) in enumerate(zip(queries, responses, strict=True), 1):
        rows = [offer for offer in _reported(response, gaps) if offer.in_stock is not False]
        for pick in _line_options(position, query, rows, plan, request.profile, in_stock_only, freshness, gaps):
            choices.setdefault(pick.key, {}).setdefault(position, []).append(pick)
    rated = {(r.source, r.store_key) for r in request.delivery.rates} if request.delivery else set()
    seeds: set[_Key] = set()
    if len(choices) > _MAX_STORES:
        gaps.add("search_limit")
        # Keep room for the standard and buyer seeds of all 15 lines, not the first 32 IDs.
        for index in range(1, len(queries) + 1):
            slots = [p for store in choices.values() for p in store.get(index, ())]
            if slots:
                seeds.add(min(slots, key=lambda p: (p.standard, p.tie)).key)
                seeds.add(min(slots, key=lambda p: (p.seed, p.tie)).key)
    keys = sorted(choices, key=lambda k: (k not in seeds, k not in rated, -len(choices[k]), k))
    catalog = {k: choices[k] for k in keys[:_MAX_STORES]}
    if len({index for store in catalog.values() for index in store}) != len(queries):
        gaps.add("incomplete_items")
    return catalog


# END_BLOCK_LINE_CHOICES


# START_BLOCK_GROUP_QUOTES
def _variants(slots: list[list[_Pick]], limit: int, gaps: set[str]) -> Iterator[tuple[_Pick, ...]]:
    """Seed both minima first, but settle actual merchandise and charges on full assignments."""
    if not slots or not all(slots):
        return
    choices = [sorted(items, key=lambda p: (p.seed, p.standard, p.tie)) for items in slots]
    if prod(map(len, choices)) <= limit:
        yield from product(*choices)
        return
    gaps.add("search_limit")
    regular = tuple(min(items, key=lambda p: (p.standard, p.tie)) for items in choices)
    buyer = tuple(items[0] for items in choices)
    # Even if many line offers cannot stack, try each individual improvement to the standard cart.
    seeds = [buyer, regular, *((*regular[:i], pick, *regular[i + 1 :]) for i, pick in enumerate(buyer))]
    seen: set[tuple[int, ...]] = set()
    for stream in (seeds, product(*choices)):
        for picks in stream:
            if len(seen) >= limit:
                return
            key = tuple(p.index for p in picks)
            if key not in seen:
                seen.add(key)
                yield picks


@dataclass(frozen=True, slots=True)
class _Order:
    picks: tuple[_Pick, ...]
    choice: CheckoutChoice

    @property
    def base(self) -> int:
        return self.choice.order.quoted

    @property
    def buyer(self) -> int:
        return self.choice.paid

    @property
    def key(self) -> _Key:
        return self.picks[0].key

    def detail(self, personalized: bool) -> CheckoutOrder:
        return CheckoutOrder(
            source=self.key[0],
            store_key=self.key[1],
            lines=[p.detail() for p in self.picks],
            base_goods_rub=self.base / 100,
            goods_rub=(self.buyer if personalized else self.base) / 100,
            applications=self.choice.receipt().applications if personalized else [],
        )


def _stock_ok(picks: tuple[_Pick, ...], gaps: set[str], require_counts: bool) -> bool:
    aliases: dict[tuple[str, str], list[_Pick]] = {}
    for pick in picks:
        aliases.setdefault((pick.ref.product_id, pick.ref.variant_id), []).append(pick)
    # All picks belong to one storefront. Every reported limit constrains the full SKU count.
    for rows in aliases.values():
        units = sum(p.ref.purchase.sale_units if p.ref.purchase else 1 for p in rows)
        for pick in rows:
            limit = pick.stock_limit
            if limit is None and pick.offer.sale_terms.listing_limit is not None:
                # A prior maximum can veto a plan, never prove current availability.
                limit = _available(pick.offer, include_listing_limit=True)
                if limit is None:
                    return False
            if limit is not None and units > limit:
                return False
        if units > 1 and any(p.stock_limit is None for p in rows):
            gaps.add("stock_unknown")
            if require_counts:
                return False
    return True


@dataclass(slots=True)
class _Quotes:
    """Local memoization keyed by actual query/candidate indices, never by title or by chain."""

    request: CheckoutRequest
    gaps: set[str]
    require_counts: bool
    cache: dict[tuple[tuple[int, int], ...], tuple[_Order, ...]] = field(default_factory=dict)
    work: int = 0
    stock_conflict: bool = False

    def quote(self, picks: tuple[_Pick, ...]) -> tuple[_Order, ...]:
        key = tuple((p.line, p.index) for p in picks)
        if key in self.cache:
            return self.cache[key]
        if len(self.cache) >= _MAX_QUOTES or self.work >= _MAX_WORK:
            self.gaps.add("search_limit")
            return ()
        self.cache[key] = self._price(picks)
        return self.cache[key]

    def _price(self, picks: tuple[_Pick, ...]) -> tuple[_Order, ...]:
        if not _stock_ok(picks, self.gaps, self.require_counts):
            self.stock_conflict = True
            return ()
        source, store = picks[0].key
        rules = [rule for rule in self.request.rules if (rule.source, rule.store_key) == (source, store)]
        choices, work, gaps = checkout_choices(
            {p.query: p.ref for p in picks},
            self.request.profile,
            rules,
            work_limit=_MAX_WORK - self.work,
            stock_by_line={p.query: p.stock_limit for p in picks if p.ref.purchase is None},
        )
        self.work += work
        self.gaps.update(gaps)
        return tuple(_Order(picks, choice) for choice in choices)

    def assignment(self, picks: tuple[_Pick, ...]) -> tuple[tuple[_Order, ...], ...]:
        by_store: dict[_Key, list[_Pick]] = {}
        for pick in picks:
            by_store.setdefault(pick.key, []).append(pick)
        orders = []
        for key in sorted(by_store):
            options = self.quote(tuple(by_store[key]))
            if not options:
                return ()
            orders.append(options)
        return tuple(orders)


# END_BLOCK_GROUP_QUOTES


# START_BLOCK_DELIVERY
def _store_row(picks: Sequence[_Pick]) -> StoreBasketTotal:
    from compare_connector.basket import StoreBasketTotal

    source, store = picks[0].key
    return StoreBasketTotal(
        source=source,
        store_key=store,
        matched_items=[p.query for p in picks],
        item_prices_rub={p.query: p.standard / 100 for p in picks},
        item_offers={p.query: p.ref for p in picks},
        total_rub=sum(p.standard for p in picks) / 100,
    )


def _branches(
    basket: BasketResponse,
    catalog: _Catalog,
    queries: list[str],
    options: DeliveryOptions | None,
    gaps: set[str],
) -> dict[_Key, delivery._Branch]:
    if options is None:
        return {}
    # Only used for coverage and rate filtering. A representative is NOT the final selected SKU.
    rows = [_store_row([slot[0] for slot in slots.values()]) for slots in catalog.values()]
    scope = basket.model_copy(update={"single_store_totals": rows})
    branches = delivery._branches(scope, options, queries, True, gaps)
    return {(b.row.source, b.row.store_key): b for b in branches}


@dataclass(slots=True)
class _Scenario:
    """Extend the delivery search by one dimension: the selected SKU for each assigned line."""

    personalized: bool
    queries: list[str]
    options: DeliveryOptions | None
    branches: dict[_Key, delivery._Branch]
    search: delivery._Search = field(default_factory=delivery._Search)
    singles: dict[_Key, delivery._Search] = field(default_factory=dict)
    goods: int | None = None
    merchandise: tuple[_Order, ...] = ()
    winners: dict[int, tuple[_Order, ...]] = field(default_factory=dict)

    def consider(self, orders: tuple[_Order, ...]) -> None:
        goods = sum(o.buyer if self.personalized else o.base for o in orders)
        if self.goods is None or (goods, len(orders)) < (self.goods, len(self.merchandise)):
            self.goods, self.merchandise = goods, orders
        if self.options is None or not all(o.key in self.branches for o in orders):
            return

        # Use the same tariff, minimum, whole-order surcharge and global cap machinery as
        # plan_delivery. Each candidate has its own subtotal cache, valid for these SKUs only.
        assignment = []
        prices = {}
        for order in orders:
            prices[order.key] = order.buyer / 100
            branch = delivery._Branch(
                _store_row(order.picks),
                {p.line: p.standard for p in order.picks},
                self.branches[order.key].rates,
                {p.line for p in order.picks if delivery._requires_pickup(p.ref)},
            )
            assignment.append((branch, tuple(p.line for p in order.picks)))

        def subtotal(refs: dict[str, BasketOfferRef]) -> float:
            ref = next(iter(refs.values()))
            return prices[(ref.source, ref.store_key)]

        adjust = subtotal if self.personalized else None
        count = len(orders)
        before = self.search.by_count.get(count)
        self.search.consider(assignment, self.queries, adjust, self.options)
        if self.search.by_count.get(count) is not before:
            self.winners[count] = orders
        if count == 1:
            branch_search = self.singles.setdefault(orders[0].key, delivery._Search())
            branch_search.consider(assignment, self.queries, adjust, self.options)

    @property
    def goods_rub(self) -> float | None:
        return self.goods / 100 if self.goods is not None else None

    def single_total(self, key: _Key) -> float | None:
        single = self.singles.get(key)
        return single.by_count[1].total_rub if single and 1 in single.by_count else None

    def report(self, gaps: set[str]) -> delivery.DeliveryReport | None:
        if self.options is None:
            return None
        self.search.gaps.update(gaps)
        result = self.search.report()
        if not result.complete:
            for plan in result.plans:
                plan.goods_savings_rub = plan.net_savings_rub = None
        return result


# END_BLOCK_DELIVERY


# START_BLOCK_PLANNING
@dataclass(slots=True)
class _Planning:
    quotes: _Quotes
    standard: _Scenario
    buyer: _Scenario | None
    minima: dict[_Key, tuple[_Order | None, _Order | None]] = field(default_factory=dict)
    buyer_trials: int = 0

    @property
    def active(self) -> _Scenario:
        return self.buyer or self.standard

    def _consider(self, options: tuple[tuple[_Order, ...], ...]) -> None:
        # These choices differ only in coupon submission, not in SKUs or the standard cost.
        self.standard.consider(tuple(group[0] for group in options))
        if self.buyer is None:
            return
        feasible = False
        for orders in product(*options):
            if self.buyer_trials >= _MAX_BUYER_TRIALS:
                self.quotes.gaps.add("search_limit")
                return
            self.buyer_trials += 1
            claims = [claim for order in orders for claim in order.choice.claims]
            if len(set(claims)) != len(claims):
                continue  # Another submission may release this one-use right for a different branch.
            feasible = True
            self.buyer.consider(orders)
        if not feasible:
            self.quotes.gaps.add("shared_entitlement")

    def singles(self, catalog: _Catalog) -> None:
        limit = min(256, _MAX_SINGLES // max(1, len(catalog)))
        for key, slots in catalog.items():
            standard = buyer = None
            for picks in _variants(list(slots.values()), limit, self.quotes.gaps):
                options = self.quotes.quote(picks)
                if not options:
                    continue
                order = options[0]  # The merchandise minimum is independent of the delivered optimum.
                if standard is None or order.base < standard.base:
                    standard = order
                if self.buyer and (buyer is None or order.buyer < buyer.buyer):
                    buyer = order
                if len(slots) == len(self.standard.queries):
                    self._consider((options,))
            self.minima[key] = standard, buyer

    def splits(self, catalog: _Catalog) -> None:
        if len(catalog) < 2:
            return
        size = len(self.standard.queries)
        gaps = self.quotes.gaps
        if self.active.options is None:
            # Merchandise-only requests have neither a fee nor an implicit delivery store count.
            slots = [[p for shop in catalog.values() for p in shop.get(i, ())] for i in range(1, size + 1)]
            for picks in _variants(slots, _MAX_SPLITS, gaps):
                if len({p.key for p in picks}) > 1 and (orders := self.quotes.assignment(picks)):
                    self._consider(orders)
            return
        branches = list(self.active.branches.values())
        for count in range(2, min(self.active.options.max_stores, len(branches), size) + 1):
            remaining = _MAX_SPLITS
            for assignment in delivery._assignments(branches, size, count, gaps):
                if remaining == 0:
                    gaps.add("search_limit")
                    break
                slots = [catalog[(b.row.source, b.row.store_key)][line] for b, lines in assignment for line in lines]
                for picks in _variants(slots, min(remaining, 256), gaps):
                    remaining -= 1
                    if orders := self.quotes.assignment(picks):
                        self._consider(orders)

    def store(self, key: _Key, comparable: bool) -> StoreCheckout:
        standard, buyer = self.minima[key]
        matched = [p.line for p in standard.picks] if standard else []
        missing = [i for i in range(1, len(self.standard.queries) + 1) if i not in matched]
        ordinary = standard.detail(False) if standard else None
        personal = buyer.detail(True) if buyer else None
        baseline = self.standard.single_total(key)
        payable = self.buyer.single_total(key) if self.buyer else None
        return StoreCheckout(
            source=key[0],
            store_key=key[1],
            complete_coverage=not missing,
            matched_lines=matched,
            missing_lines=missing,
            standard=ordinary,
            personalized=personal,
            savings_rub=_difference(
                ordinary.goods_rub if ordinary else None,
                personal.goods_rub if personal else None,
                comparable and not missing,
            ),
            standard_total_rub=baseline,
            personalized_total_rub=payable,
            net_savings_rub=_difference(baseline, payable, comparable and not missing),
        )

    def result(self) -> CheckoutReport:
        goods_gaps = self.quotes.gaps.copy()
        if self.standard.goods is None:
            goods_gaps.add("stock_conflict" if self.quotes.stock_conflict else "incomplete_items")

        # Missing fees block net and per-store savings, not the basket’s goods-only comparison.
        gaps = goods_gaps.union(self.standard.search.coverage_gaps, self.active.search.coverage_gaps)
        checkout_complete = not gaps
        baseline = self.standard.report(gaps)
        charged = self.buyer.report(gaps) if self.buyer else baseline
        standard_total = baseline.plans[0].total_rub if baseline and baseline.plans else None
        total = charged.plans[0].total_rub if charged and charged.plans else None
        standard_goods = self.standard.goods_rub
        personal_goods = self.buyer.goods_rub if self.buyer else None
        chosen = self.active.merchandise
        if charged is not None:
            chosen = self.active.winners[len(charged.plans[0].groups)] if charged.plans else ()
        stores = [self.store(key, checkout_complete) for key in self.minima]
        stores.sort(key=_store_rank)
        selected = [order.detail(self.buyer is not None) for order in chosen]
        has_extras = any(
            a.extra_purchases for o in [*selected, *(s.personalized for s in stores)] if o for a in o.applications
        )
        return CheckoutReport(
            complete=checkout_complete,
            gaps=sorted(gaps),
            cost_status="unpriced" if not chosen else "partial" if gaps else "estimate" if charged else "goods_only",
            explanation=(
                "Merchandise minima exclude fees. Delivery totals are estimates using declared tariffs and eligible "
                "promotions after assigning SKUs; a different basket can win after fees. No charge or eligibility is verified live."
                if charged
                else "Merchandise estimates only; delivery fees and service charges were not supplied or assumed free."
            )
            + (
                " Extra-pack amounts compare merchandise only; fees and delivery minima must be recalculated."
                if has_extras
                else ""
            )
            + (" Partial evidence: no optimum claimed. See gaps." if gaps else ""),
            stores=stores,
            standard_goods_rub=standard_goods,
            personalized_goods_rub=personal_goods,
            goods_savings_rub=_difference(standard_goods, personal_goods, not goods_gaps),
            standard_total_rub=standard_total,
            total_rub=total,
            net_savings_rub=_difference(standard_total, total, self.buyer is not None and checkout_complete),
            selected=selected,
            delivery=charged,
            standard_delivery=baseline if self.buyer else None,
        )


def _store_rank(row: StoreCheckout) -> tuple[int, float, str, str]:
    order = row.personalized or row.standard
    return (len(row.missing_lines), order.goods_rub if order else float("inf"), row.source, row.store_key)


def _historical_estimate(
    result: CheckoutReport,
    basket: BasketResponse,
    responses: Sequence[CompareResponse],
    request: CheckoutRequest,
    freshness: FreshnessPolicy | None,
) -> None:
    """An optional, fees-only diagnostic may describe an existing historical basket, never select it."""
    if (
        result.total_rub is not None
        or request.profile is not None
        or request.delivery is None
        or freshness is None
        or freshness.require_fresh
        or freshness.verify_before_recommendation
        or "freshness_excluded" not in result.gaps
        or not basket.complete
        or not basket.split_complete
    ):
        return
    if any(not r.offers or len(r.offers) > _MAX_ALTERNATIVES for r in responses) or not all(
        o.freshness
        and o.freshness.status == "stale"
        and o.in_stock is True
        and o.sale_terms.basis == "pack"
        and o.freshness.card_in_stock is not False
        and not o.sale_terms.online_tiers
        and o.freshness.verification_status not in ("verification_failed", "verification_mismatch")
        for r in responses
        for o in r.offers
    ):
        return
    historical = delivery.plan_delivery(basket, request.delivery)
    if historical.complete and historical.plans:
        result.total_rub = historical.plans[0].total_rub
        result.cost_status = "partial"
        result.explanation += " Historical ordinary total only: stale offers cannot be selected or recommended."


# START_CONTRACT: plan_checkout
# PURPOSE: Compare standard and optional buyer totals over all retained candidates before output trimming.
# INPUTS: Untrimmed basket and aligned responses, explicit scenario, original quantity plan and freshness controls.
# OUTPUTS: Separate goods and charged estimates. Partial coverage is not a full checkout or a savings claim.
# SIDE_EFFECTS: None. No order may spend another branch’s stock, benefits or merchandise subtotal.
def plan_checkout(
    basket: BasketResponse,
    responses: Sequence[CompareResponse],
    *,
    request: CheckoutRequest,
    plan: BasketPlan | None = None,
    in_stock_only: bool = False,
    freshness: FreshnessPolicy | None = None,
    limit: int = 24000,
) -> CheckoutReport:
    queries = _align(basket, responses, plan)
    gaps: set[str] = set()
    if not basket.complete or any(not item.complete or item.sources_failed for item in basket.items):
        gaps.add("partial_sources")
    catalog = _catalog(queries, responses, plan, request, in_stock_only, freshness, gaps)
    options = request.delivery
    ordinary = _Scenario(False, queries, options, _branches(basket, catalog, queries, options, gaps))
    buyer = None
    if request.profile is not None:
        if options and request.profile.subscriptions:
            # Only exact, declared subscription names can unlock a tariff; Pay does not imply Plus.
            available = list(dict.fromkeys([*options.subscriptions, *request.profile.subscriptions]))
            options = options.model_copy(update={"subscriptions": available})
        buyer = _Scenario(True, queries, options, _branches(basket, catalog, queries, options, gaps))
    strict_counts = freshness is not None and freshness.verify_before_recommendation
    planning = _Planning(_Quotes(request, gaps, strict_counts), ordinary, buyer)
    planning.singles(catalog)
    planning.splits(catalog)
    result = planning.result()
    _historical_estimate(result, basket, responses, request, freshness)
    return fit_checkout(result, min(limit, ANSWER_CHAR_LIMIT))


# END_CONTRACT: plan_checkout
# END_BLOCK_PLANNING
