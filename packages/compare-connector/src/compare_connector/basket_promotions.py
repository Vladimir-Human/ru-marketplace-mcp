"""Qualified promotion plans for a single, already selected storefront checkout.

START_MODULE_CONTRACT
PURPOSE: Compare actual merchandise payments, not the sum of advertised discounts.
SCOPE: Pure and bounded by basket size, rule count and complete sets. Do not choose, add or mutate products.
DEPENDS: basket (types only), grocery_pricing, promotion_rules; stdlib collections.abc, dataclasses, typing.
LINKS: M-BASKET-PROMOTIONS; M-COMPARE-BASKET; R-BASKET-PROMOTIONS.groups; R-BASKET-PROMOTIONS.threshold;
       R-BASKET-PROMOTIONS.compatibility; R-BASKET-PROMOTIONS.safety; R-COMPARE-BASKET.store; R-NO-FABRICATION.
KEYWORDS: SKU renaming, equal prices, tied packs, shared stock, merchant priority, net spend, repeat limits.
END_MODULE_CONTRACT
START_MODULE_MAP
  _order: Preserve quoted bases and pool confirmed units of exactly the same SKU only within one store.
  _match / _basket_candidate: Check every required pool and price its initial selection or the entire basket.
  _assign_units: Resolve collisions only among equally priced members of the same selector.
  _skips_automatic_price: Reject inflated net spend when a compatible automatic rate still fits.
  _priority_winner: Discard combinations beaten by any feasible competitor, not just the current cheapest.
  _select: Compare the legal winner of a bounded search with the original online quote.
  checkout_choices: Reprice optional coupon submissions without changing automatic prices or stock.
  validate_promotion_rules: Reject untyped, conflicting and unbounded rule sets before any dispatch.
  price_group / price_store / promotion_total: Explain a selected order or quote a delivery solver subset.
END_MODULE_MAP
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from compare_connector.grocery_pricing import Pack, attached_promotions, pack_candidates
from compare_connector.promotion_rules import (
    MAX_BASKET_RULES,
    MAX_UNITS,
    BasketPricing,
    BasketPromotionRule,
    Candidate,
    ExtraPurchase,
    Fact,
    PromotionGroup,
    PromotionParticipant,
    ShopperProfile,
    assess,
    kopecks,
)

if TYPE_CHECKING:
    from compare_connector.basket import BasketOfferRef, StoreBasketTotal

_MAX_LINES = 15
_MAX_COMBINATIONS = 1 << MAX_BASKET_RULES
_MAX_SUBMISSIONS = 128  # Per distinct fixed-SKU group. The outer planner also meters total work.
_Sku = tuple[str, str]


# START_BLOCK_CHECKOUT
@dataclass(frozen=True, slots=True)
class _Order:
    source: str
    store_key: str
    packs: tuple[Pack, ...]
    regular: int
    quoted: int

    @property
    def spend(self) -> int | None:
        if all(p.product_id and p.price is not None and p.stock is True for p in self.packs):
            return self.regular
        return None


def _combine(left: Pack, right: Pack) -> Pack | None:
    # Aliases of a SKU must not reset its stock, minimum or discounted-unit cap.
    if (left.price, left.promotions, left.category) != (right.price, right.promotions, right.category):
        return None
    known = [n for n in (left.available, right.available) if n is not None]
    same_measure = (left.pack_size, left.unit) == (right.pack_size, right.unit)
    return replace(
        left,
        units=left.units + right.units,
        available=min(known) if known else None,
        in_stock=True if left.in_stock and right.in_stock else None,
        unit=left.unit if same_measure else "package",
        pack_size=left.pack_size if same_measure else 1,
        surplus=left.surplus + right.surplus if same_measure else 0,
    )


def _order(
    offers: Mapping[str, BasketOfferRef], stock_by_line: Mapping[str, int | None] | None = None
) -> _Order | None:
    if len(offers) > _MAX_LINES:
        raise ValueError("too many lines for a basket promotion")
    stores = {(o.source, o.store_key) for o in offers.values()}
    if len(stores) != 1:
        return None
    source, store = stores.pop()
    if not source or (source == "yandex_eda" and not store):
        return None
    packs: dict[tuple[str, str], Pack] = {}
    unknown_stock: set[tuple[str, str]] = set()
    text_stock = stock_by_line or {}
    regular = quoted = 0
    for query, offer in offers.items():
        cost = offer.purchase
        units = cost.sale_units if cost else 1
        price = kopecks(offer.price_rub)
        original = kopecks(cost.regular_total_rub) if cost else price
        checkout = kopecks(offer.checkout_rub)
        if (
            offer.in_stock is False
            or not 1 <= units <= MAX_UNITS
            or price is None
            or original is None
            or checkout is None
            or checkout > original
        ):
            return None
        if cost and (cost.estimated or cost.basis != "pack"):
            price = None  # Preserve the weighted estimate but do not use it to prove an entitlement.
        elif original != price * units:
            return None
        pack = Pack(
            product_id=offer.product_id,
            variant_id=offer.variant_id,
            units=units,
            price=price,
            available=cost.available_sale_units if cost else text_stock.get(query),
            in_stock=offer.in_stock,
            promotions=attached_promotions(offer),
            store_key=store,
            category=getattr(offer, "category", ""),
            unit=cost.unit if cost else "package",
            pack_size=cost.purchased_quantity / units if cost else 1,
            surplus=cost.surplus if cost else 0,
        )
        if pack.available is None:
            unknown_stock.add(pack.key)
        old = packs.get(pack.key)
        combined = _combine(old, pack) if old is not None else pack
        if combined is None or combined.stock is False or combined.units > MAX_UNITS:
            return None
        packs[pack.key] = combined
        regular += original
        quoted += checkout
    # Known limits constrain allocation, but an unknown alias cannot borrow proof for a discount.
    for key in unknown_stock:
        packs[key] = replace(packs[key], available=None)
    return _Order(source, store, tuple(packs[key] for key in sorted(packs)), regular, quoted)


# END_BLOCK_CHECKOUT


# START_BLOCK_BENEFITS
@dataclass(frozen=True, slots=True)
class _Match:
    count: int
    participants: list[PromotionParticipant]
    subtotal: int
    checks: list[Fact]
    extras: list[ExtraPurchase]
    extra_cost: int = 0


def _pool(order: _Order, group: PromotionGroup) -> list[Pack]:
    if group.category is not None:
        return [p for p in order.packs if p.category == group.category]
    keys = {(target.product_id, target.variant_id) for target in group.products}
    return [p for p in order.packs if p.key in keys]


def _match(order: _Order, term: BasketPromotionRule) -> _Match:
    """Count whole sets arithmetically. Never expand stock, infer categories or double-use a sale unit."""
    if not term.groups:
        return _Match(1, [p.participant(p.units) for p in order.packs], order.regular, [], [])

    pools: list[list[Pack]] = []
    seen: set[tuple[str, str]] = set()
    checks: list[Fact] = []
    count = term.max_applications
    for i, group in enumerate(term.groups):
        pool = _pool(order, group)
        known = all(p.category if group.category is not None else p.product_id for p in order.packs)
        # Overlapping selectors do not specify which set consumes the shared SKU.
        if any(p.key in seen for p in pool):
            checks.append(("overlapping_groups", None))
        seen.update(p.key for p in pool)
        sets = sum(p.units for p in pool) // group.quantity
        count = min(count, sets)
        checks.append((f"group:{i + 1}:qty={group.quantity}", sets >= 1 if known else None))
        pools.append(pool)

    subtotal = extra_cost = 0
    participants: list[PromotionParticipant] = []
    extras: list[ExtraPurchase] = []
    for group, pool in zip(term.groups, pools, strict=True):
        needed = group.quantity * max(1, count)
        if sum(p.units for p in pool) > needed and len({p.price for p in pool}) > 1 and term.selection == "unknown":
            checks.append(("selection_order", None))
            continue
        direction = -1 if term.selection == "most_expensive" else 1
        # The key stabilizes a standalone receipt, not a claim on a particular tied unit.
        for pack in sorted(pool, key=lambda p: (direction * (p.price or 0), p.key)):
            taken = min(needed, pack.units)
            participants.append(pack.participant(taken))
            if pack.price is not None:
                subtotal += taken * pack.price
            needed -= taken
            if not needed:
                break
        if needed:
            # A spend projection requires a concrete, priced and available SKU for every shortage.
            extra = pool[0].extra(needed) if len(pool) == 1 else None
            if extra is not None and pool[0].price is not None:
                extras.append(extra)
                extra_cost += needed * pool[0].price
    if len(extras) != sum(fact is False for _, fact in checks) or any(fact is None for _, fact in checks):
        extras, extra_cost = [], 0
    return _Match(count, participants, subtotal, checks, extras, extra_cost)


def _discount(term: BasketPromotionRule, subtotal: int, count: int = 1) -> int:
    if term.kind == "free_item":
        return subtotal
    if (price := kopecks(term.bundle_price_rub)) is not None:
        reduction = subtotal - count * price
    elif (fixed := kopecks(term.discount_rub)) is not None:
        reduction = count * fixed
    elif (basis_points := kopecks(term.percent_off)) is not None:
        # Whole-group cash reduction, half-up once, not once per participant.
        reduction = (subtotal * basis_points + 5000) // 10_000
    else:
        return 0
    cap = kopecks(term.max_discount_rub)
    return min(reduction, cap) if cap is not None else reduction


def _basket_candidate(order: _Order, term: BasketPromotionRule, profile: ShopperProfile) -> Candidate:
    match = _match(order, term)
    spend = order.spend
    if spend is not None and term.kind == "free_item":
        spend -= match.subtotal  # A gift cannot finance its own threshold.
    facts: list[Fact] = [("confirmed_packs", True if spend is not None else None), *match.checks]
    discount = _discount(term, match.subtotal, match.count) if match.count else 0
    if discount >= order.regular or (discount > 0 and discount >= match.subtotal and term.kind != "free_item"):
        facts.append(("cash_amount", None))
    basis = "group" if term.groups else "order"
    if term.kind == "free_item":
        basis = "spend_excluding_gift"
    elif term.percent_off is not None:
        basis += f":{term.percent_off:g}%"
    elif term.bundle_price_rub is not None:
        basis += ":fixed_price"
    else:
        basis += ":amount_off"
    record = assess(
        order.source,
        term,
        profile,
        facts=facts,
        participants=match.participants,
        spend=spend,
        required_quantity=sum(g.quantity for g in term.groups) or None,
        basis=basis,
    )
    qualifying_cost = None
    if match.extras and spend is not None and term.confirmed and record.shopper_eligibility == "eligible":
        larger = match.subtotal + match.extra_cost
        alternate = _discount(term, larger)
        if 0 < alternate < larger and spend + match.extra_cost >= (kopecks(term.min_spend_rub) or 0):
            record.extra_purchases = match.extras
            qualifying_cost = order.regular + match.extra_cost - alternate
    return Candidate(term, record, match.subtotal, discount, match.count, qualifying_cost)


# END_BLOCK_BENEFITS


# START_BLOCK_SELECTION
def _standalone(order: _Order, choice: Candidate, profile: ShopperProfile) -> Candidate:
    """With most-expensive-first selection, a later set can cost more than its regular items.

    A new set never has higher shelf value than the previous one. Find the first maximum of
    the resulting concave savings curve without visiting each unit or each possible set.
    """
    term = choice.term
    if (
        not isinstance(term, BasketPromotionRule)
        or term.selection != "most_expensive"
        or not term.bundle_price_rub
        or choice.count < 2
        or choice.record.eligibility != "eligible"
    ):
        return choice
    options = {choice.count: choice}
    low, high = 1, choice.count
    while low < high:
        mid = (low + high) // 2
        for count in (mid, mid + 1):
            if count not in options:
                reduced = term.model_copy(update={"max_applications": count})
                options[count] = _basket_candidate(order, reduced, profile)
        if options[mid + 1].discount > options[mid].discount:
            low = mid + 1
        else:
            high = mid
    return options[low]


def _order_wide(choice: Candidate) -> bool:
    return isinstance(choice.term, BasketPromotionRule) and not choice.term.groups


def _depends_on_spend(choice: Candidate) -> bool:
    return choice.term.min_spend_rub is not None or (
        isinstance(choice.term, BasketPromotionRule) and not choice.term.groups and choice.term.percent_off is not None
    )


def _conflict(left: Candidate, right: Candidate) -> str | None:
    a, b = left.term, right.term
    if (
        a.stackability == "exclusive"
        or b.stackability == "exclusive"
        or a.promotion_id in b.excludes
        or b.promotion_id in a.excludes
        or (a.payment_method and b.payment_method and a.payment_method != b.payment_method)
    ):
        return "exclusive"
    if a.stackability != "stackable" or b.stackability != "stackable":
        return "stackability_unknown"
    for choice in (left, right):
        if _depends_on_spend(choice) and choice.term.spend_basis == "unknown":
            return "spend_basis_unknown"
    # Pack/group replacements settle before order-wide discounts. Within each phase an
    # order-dependent result needs a known sequence, not a tie broken by a promotion ID.
    if (
        _order_wide(left) == _order_wide(right)
        and a.priority == b.priority
        and any(_depends_on_spend(c) and c.term.spend_basis == "after_discounts" for c in (left, right))
    ):
        return "priority_unknown"
    return None


# START_CONTRACT: _assign_units
# PURPOSE: Find a joint allocation without changing the quantity at any selector or price.
# INPUTS: Purchased packs and a fresh trial of compatible, individually qualified rules.
# OUTPUTS: Whether the trial fits; each sale unit funds at most one pack/group discount.
# SIDE_EFFECTS: Replace only the trial records that move, never the input offers or other trials.
def _assign_units(order: _Order, trial: dict[int, Candidate]) -> bool:
    free = {pack.key: pack.units for pack in order.packs}
    for choice in trial.values():
        if not _order_wide(choice):
            for p in choice.record.participants:
                free[p.product_id, p.variant_id] -= p.sale_units
    if all(n >= 0 for n in free.values()):
        return True
    if sum(free.values()) < 0:
        return False

    # One fixed rule/count combination is a capacity problem, not a new search over
    # permutations. Pack rates are immovable. Qualified selectors within a rule are disjoint.
    used: dict[int, dict[_Sku, int]] = {}
    moves: dict[_Sku, list[tuple[int, list[_Sku]]]] = {key: [] for key in free}
    for i, choice in trial.items():
        term = choice.term
        if not isinstance(term, BasketPromotionRule) or not term.groups:
            continue
        used[i] = {(p.product_id, p.variant_id): p.sale_units for p in choice.record.participants}
        for group in term.groups:
            by_price: dict[int, list[_Sku]] = {}
            for pack in _pool(order, group):
                if pack.price is not None:
                    by_price.setdefault(pack.price, []).append(pack.key)
            for tied in by_price.values():
                if len(tied) > 1:
                    for key in tied:
                        moves[key].append((i, tied))

    def route(start: _Sku) -> list[tuple[int, _Sku, _Sku]]:
        # Shortest residual path to a spare pack, possibly through several other rules.
        paths: dict[_Sku, list[tuple[int, _Sku, _Sku]]] = {start: []}
        pending = [start]
        while pending:
            source = pending.pop(0)
            for index, tied in moves[source]:
                if not used[index].get(source):
                    continue
                for target in tied:
                    if target in paths:
                        continue
                    paths[target] = [*paths[source], (index, source, target)]
                    if free[target] > 0:
                        return paths[target]
                    pending.append(target)
        return []

    changed: set[int] = set()
    for key in free:
        while free[key] < 0:
            path = route(key)
            if not path:
                # Every reachable SKU is full and none of its claims can leave that set.
                return False
            end = path[-1][2]
            # Transfer a whole bottleneck at once; never expand a quantity into individual packs.
            amount = min(-free[key], free[end], *(used[i][source] for i, source, _ in path))
            free[key] += amount
            free[end] -= amount
            for i, source, target in path:
                used[i][source] -= amount
                used[i][target] = used[i].get(target, 0) + amount
                changed.add(i)
    for i in changed:
        parts = [pack.participant(used[i][pack.key]) for pack in order.packs if used[i].get(pack.key)]
        choice = trial[i]
        trial[i] = replace(choice, record=choice.record.model_copy(update={"participants": parts}))
    return True


# END_CONTRACT: _assign_units


def _combine_discounts(
    order: _Order,
    current: dict[int, Candidate],
    saved: int,
    index: int,
    choice: Candidate,
) -> tuple[dict[int, Candidate] | None, str]:
    for prior in current.values():
        conflict = _conflict(prior, choice)
        if conflict:
            return None, conflict
    trial = {**current, index: choice}
    if not _order_wide(choice) and not _assign_units(order, trial):
        return None, "units_already_used"
    term = choice.term
    remaining = order.regular - saved
    if term.spend_basis == "after_discounts":
        spend = remaining - choice.subtotal if term.kind == "free_item" else remaining
        if spend < (kopecks(term.min_spend_rub) or 0):
            return None, "below_threshold_after_discounts"
    if isinstance(term, BasketPromotionRule) and not term.groups:
        basis = remaining if term.spend_basis == "after_discounts" else order.regular
        choice = replace(choice, subtotal=remaining, discount=_discount(term, basis))
        trial[index] = choice
    if not 0 < choice.discount < remaining:
        return None, "unsupported_combined_amount"
    return trial, "alternative_checkout"


def _skips_automatic_price(
    order: _Order, automatic: list[tuple[int, Candidate]], selected: dict[int, Candidate]
) -> bool:
    """Neither coupons nor automatic rules can inflate spend by skipping a compatible earlier rate."""
    last = max((i for i, c in selected.items() if c.term.spend_basis == "after_discounts"), default=-1)
    for index, choice in automatic:
        if index >= last:
            break
        if index in selected:
            continue
        # Check capacity and exclusions against the entire selection. Only predecessors
        # can affect the amount on which this automatic rule itself would be assessed.
        before = sum(c.discount for i, c in selected.items() if i < index)
        additional, _ = _combine_discounts(order, selected, before, index, choice)
        if additional is not None:
            return True
    return False


# START_CONTRACT: _priority_winner
# PURPOSE: Resolve all competing rule sets before using price to break ties.
# INPUTS: Submitted rules, bounded stackable indices and the best feasible payment per rule mask.
# OUTPUTS: Savings and applications for the cheapest set not beaten on merchant priority.
# SIDE_EFFECTS: None. No new checkout, repeat or coupon trials.
def _priority_winner(
    choices: list[Candidate], stackable: list[int], plans: dict[int, tuple[int, dict[int, Candidate]]]
) -> tuple[int, dict[int, Candidate]]:
    # required[subset] is the intersection of all feasible sets containing that subset.
    # Propagate down one rule at a time, not all pairs of plans. Only stackable rules
    # form combinations, so their subsets fit the same bound as the repeat search.
    required = {mask: mask for mask in plans}
    for i in stackable:
        bit = 1 << i
        for mask in tuple(required):
            if mask & bit:
                subset = mask ^ bit
                required[subset] = required.get(subset, required[mask]) & required[mask]

    # A challenger must add a rule, keep every selected rule of equal or higher
    # priority, and drop at least one lower rule. A pure extension competes on price:
    # fitting an extra rule can require fewer applications of a shared one.
    # Non-stackable rules share nothing with any other set: only their highest
    # priority can block a plan. This keeps the scan to at most one more than
    # the bounded number of stackable rules, even with many per-pack rates.
    strongest_single = max(
        (i for i, c in enumerate(choices) if c.term.stackability != "stackable" and 1 << i in plans),
        key=lambda i: choices[i].term.priority,
        default=None,
    )
    challengers = stackable if strongest_single is None else [*stackable, strongest_single]
    blockers = []
    for i in challengers:
        priority = choices[i].term.priority
        if priority and 1 << i in required:
            peers = sum(1 << j for j, other in enumerate(choices) if other.term.priority >= priority)
            blockers.append((1 << i, peers))

    best: dict[int, Candidate] = {}
    best_discount = 0
    for mask, (saved, selected) in plans.items():
        if saved <= best_discount:
            continue
        for bit, peers in blockers:
            if mask & bit:
                continue
            # A missing bit witnesses a feasible challenger that drops a lower rule.
            shared = required.get((mask & peers) | bit)
            if shared is not None and mask & ~shared:
                break
        else:
            best, best_discount = selected, saved
    return best_discount, best


# END_CONTRACT: _priority_winner


def _select(order: _Order, choices: list[Candidate], profile: ShopperProfile) -> tuple[dict[int, Candidate], list[str]]:
    """Compare feasible subsets, not independently advertised savings. Prefer the existing quote on ties."""
    best: dict[int, Candidate] = {}
    best_priority = best_discount = 0
    tier_discount = order.regular - order.quoted
    stackable: list[int] = []
    warnings: list[str] = []
    automatic: list[tuple[int, Candidate]] = []

    # The standalone pass supplies both the fallback winner and the singleton competitors
    # for a later ranked search. Unranked stacks only need the running price bound.
    singles: dict[int, Candidate] = {}
    plans: dict[int, tuple[int, dict[int, Candidate]]] = {}
    has_priorities = False

    def settle() -> tuple[dict[int, Candidate], list[str]]:
        # Even a rule that loses to the tier can block a larger discount of lower priority.
        return (best if best_discount > tier_discount else {}), warnings

    def consider(selected: dict[int, Candidate], saved: int, priority: int = 0) -> None:
        nonlocal best, best_priority, best_discount
        if automatic and _skips_automatic_price(order, automatic, selected):
            return
        if has_priorities or len(selected) == 1:
            # Counts affect savings and feasibility, not the identity of a competing rule.
            mask = sum(1 << i for i in selected)
            if mask not in plans or saved > plans[mask][0]:
                plans[mask] = saved, selected
        if not has_priorities and (priority, saved) > (best_priority, best_discount):
            best, best_priority, best_discount = selected, priority, saved

    for i, choice in enumerate(choices):
        standalone = _standalone(order, choice, profile)
        if not standalone.eligible:
            continue
        singles[i] = standalone
        if choice.term.stackability == "stackable":
            stackable.append(i)

    # The cap permits fewer applications. A second pair can consume stock needed for a better
    # mixed set. Bound the product of choices (including declining each rule), not just the IDs.
    states = 1
    for i in stackable:
        states *= choices[i].count + 1
        if states > _MAX_COMBINATIONS:
            warnings.append("promotion_limit: too many stackable alternatives; compared standalone rules only")
            break
    variants: dict[int, list[Candidate]] = {}
    if len(stackable) >= 2 and states <= _MAX_COMBINATIONS:
        for i in stackable:
            current = choices[i]
            variants[i] = [current] if current.eligible else []
            if isinstance(current.term, BasketPromotionRule):
                for repeats in range(current.count - 1, 0, -1):
                    reduced = current.term.model_copy(update={"max_applications": repeats})
                    variant = _basket_candidate(order, reduced, profile)
                    if variant.eligible:
                        variants[i].append(variant)

    if any(c.term.spend_basis == "after_discounts" for c in singles.values()):
        # Each repeat extends a prefix of each selector. The shortest profitable prefix
        # (last in descending count order) proves whether the rule fits, even if the cap
        # saves nothing or the best standalone count needs packs taken by another rule.
        automatic = [
            (i, variants[i][-1] if i in variants else c) for i, c in singles.items() if c.term.kind != "coupon"
        ]
    for i, standalone in singles.items():
        consider({i: standalone}, standalone.discount, standalone.term.priority)
    if not variants:
        return settle()

    suffix = [0] * (len(stackable) + 1)
    for pos in reversed(range(len(stackable))):
        suffix[pos] = suffix[pos + 1] + max(option.discount for option in variants[stackable[pos]])
    has_priorities = any(choices[i].term.priority for i in stackable)

    def visit(start: int, selected: dict[int, Candidate], saved: int) -> None:
        for pos in range(start, len(stackable)):
            if not has_priorities and saved + suffix[pos] <= max(best_discount, tier_discount):
                return
            i = stackable[pos]
            for variant in variants[i]:
                trial, _ = _combine_discounts(order, selected, saved, i, variant)
                if trial is None:
                    continue
                total_saved = saved + trial[i].discount
                consider(trial, total_saved)
                visit(pos + 1, trial, total_saved)

    visit(0, {}, 0)
    if has_priorities:
        best_discount, best = _priority_winner(choices, stackable, plans)
    return settle()


def _candidates(order: _Order, profile: ShopperProfile | None, rules: Sequence[BasketPromotionRule]) -> list[Candidate]:
    choices = []
    if profile is not None:
        for pack in order.packs:
            choices.extend(pack_candidates(order.source, pack, profile, spend=order.spend))
        for term in rules:
            if (term.source, term.store_key) == (order.source, order.store_key):
                choices.append(_basket_candidate(order, term, profile))
    choices.sort(key=lambda c: (_order_wide(c), -c.term.priority, c.term.promotion_id))
    return choices


@dataclass(frozen=True, slots=True)
class CheckoutChoice:
    """One legal response to a coupon submission. Expand the receipt only when displayed."""

    order: _Order
    choices: list[Candidate]
    chosen: dict[int, Candidate]
    withheld: frozenset[int]
    warnings: list[str]
    paid: int
    claims: frozenset[tuple[str, str]]

    def receipt(self) -> BasketPricing:
        return _receipt(self)


def _submit(
    order: _Order,
    choices: list[Candidate],
    profile: ShopperProfile | None,
    withheld: frozenset[int],
) -> CheckoutChoice:
    # Only optional coupons can be withheld. The store still resolves all automatic offers,
    # precedence, repeat counts, exclusions and post-discount thresholds exactly as before.
    indices = [i for i in range(len(choices)) if i not in withheld]
    chosen: dict[int, Candidate] = {}
    warnings: list[str] = []
    if profile is not None and indices:
        selected, warnings = _select(order, [choices[i] for i in indices], profile)
        chosen = {indices[i]: candidate for i, candidate in selected.items()}
    paid = order.regular - sum(c.discount for c in chosen.values()) if chosen else order.quoted
    claims: set[tuple[str, str]] = set()
    for candidate in chosen.values():
        term = candidate.term
        if term.kind == "coupon":
            claims.add((order.source, f"coupon:{term.promotion_id}"))
        if term.kind == "first_order" or term.customer in ("new", "first_order"):
            claims.add((order.source, "first_order"))
    return CheckoutChoice(order, choices, chosen, withheld, warnings, paid, frozenset(claims))


def _submissions(choices: list[Candidate]) -> Iterator[frozenset[int]]:
    """Yield indices NOT submitted. Include the original selection and the no-coupon option first."""
    yield frozenset()
    coupons = tuple(i for i, c in enumerate(choices) if c.term.kind == "coupon" and c.eligible)
    if not coupons:
        return
    all_coupons = frozenset(coupons)
    yield all_coupons

    # A jointly applied set must be pairwise compatible. Do not expand an exclusive or
    # unknown pair, even under the search cap. Count is bounded by MAX_BASKET_RULES.
    def extend(submitted: tuple[int, ...], start: int) -> Iterator[frozenset[int]]:
        for pos in range(start, len(coupons)):
            i = coupons[pos]
            if any(_conflict(choices[j], choices[i]) for j in submitted):
                continue
            active = (*submitted, i)
            if len(active) < len(coupons):
                yield all_coupons.difference(active)
                yield from extend(active, pos + 1)

    yield from extend((), 0)


# START_CONTRACT: checkout_choices
# PURPOSE: Compare feasible coupon submissions for merchandise, delivery and cross-branch claims.
# INPUTS: One storefront assignment, retained text-line stock, profile/rules, remaining work allowance.
# OUTPUTS: Merchandise-ordered options, consumed work and any evidence or enumeration gaps.
# SIDE_EFFECTS: None. No voluntary change to native rates, automatic rules or purchased quantities.
def checkout_choices(
    offers: Mapping[str, BasketOfferRef],
    profile: ShopperProfile | None,
    rules: Sequence[BasketPromotionRule],
    *,
    work_limit: int,
    stock_by_line: Mapping[str, int | None],
) -> tuple[tuple[CheckoutChoice, ...], int, set[str]]:
    validate_promotion_rules(rules)
    order = _order(offers, stock_by_line)
    if order is None:
        return (), len(offers), {"inconsistent_quotes"}
    choices = _candidates(order, profile, rules)
    gaps: set[str] = set()
    if any(c.term.kind == "coupon" and c.record.eligibility == "unknown" for c in choices):
        gaps.add("promotion_unverified")
    work = len(offers)
    distinct: dict[tuple[int, frozenset[tuple[str, str]]], CheckoutChoice] = {}
    for trial, withheld in enumerate(_submissions(choices)):
        if trial >= _MAX_SUBMISSIONS:
            gaps.add("promotion_limit")
            break
        # Bound the *nested* selection search, not only the count of coupons. A repeated
        # automatic group still consumes work every time the shopper changes the submission.
        states = 1
        for i, candidate in enumerate(choices):
            if i not in withheld and candidate.term.stackability == "stackable":
                states = min(_MAX_COMBINATIONS, states * (candidate.count + 1))
        cost = len(choices) + states
        if work + cost > work_limit:
            gaps.add("search_limit")
            work = work_limit
            break
        work += cost
        option = _submit(order, choices, profile, withheld)
        if option.warnings:
            gaps.add("promotion_limit")
        # Equal totals do not dominate one another when a different one-use right remains.
        distinct.setdefault((option.paid, option.claims), option)
    return tuple(sorted(distinct.values(), key=lambda c: c.paid)), work, gaps


# END_CONTRACT: checkout_choices


def _receipt(option: CheckoutChoice) -> BasketPricing:
    order, paid, best = option.order, option.paid, option.chosen
    saved = order.regular - paid
    applications = []
    for index, choice in enumerate(option.choices):
        if index in best:
            applications.append(best[index].applied())
        elif index in option.withheld:
            applications.append(choice.declined(paid, "coupon_declined"))
        else:
            reason = "quoted_tier_preferred"
            if best and choice.eligible:
                _, reason = _combine_discounts(order, best, saved, index, choice)
                if reason == "exclusive" and any(a.term.priority > choice.term.priority for a in best.values()):
                    reason = "higher_priority"
            applications.append(choice.declined(paid, reason))
    return BasketPricing(
        source=order.source,
        store_key=order.store_key,
        regular_total_rub=order.regular / 100,
        base_total_rub=order.quoted / 100,
        total_rub=paid / 100,
        savings_rub=(order.regular - paid) / 100 if paid < order.regular else None,
        applications=applications,
        warnings=option.warnings,
    )


# END_BLOCK_SELECTION


# START_BLOCK_PUBLIC_HOOKS
def validate_promotion_rules(rules: Sequence[BasketPromotionRule]) -> None:
    """Validate the full request once before search, not only the stores that answer."""
    if len(rules) > MAX_BASKET_RULES or not all(isinstance(r, BasketPromotionRule) for r in rules):
        raise ValueError(f"expected at most {MAX_BASKET_RULES} typed basket rules")
    if len({(r.source, r.store_key, r.promotion_id) for r in rules}) != len(rules):
        raise ValueError("duplicate promotion IDs for one storefront")


def _unavailable() -> BasketPricing:
    return BasketPricing(
        source="",
        store_key="",
        regular_total_rub=None,
        base_total_rub=None,
        total_rub=None,
        warnings=["unpriced_group: expected consistent priced offers from one storefront"],
    )


# START_CONTRACT: price_group
# PURPOSE: Price a single checkout assignment from the basket or a delivery-solver subset.
# INPUTS: Raw query -> offer mapping, request-local profile, exact store rules. None profile is standard mode.
# OUTPUTS: Merchandise totals and independent explanations. Unpriced or mixed groups never receive a zero.
# SIDE_EFFECTS: None. A subgroup cannot borrow stock or spend from outside this assignment.
def price_group(
    offers: Mapping[str, BasketOfferRef],
    *,
    profile: ShopperProfile | None = None,
    rules: Sequence[BasketPromotionRule] = (),
) -> BasketPricing:
    validate_promotion_rules(rules)
    order = _order(offers)
    if order is None:
        return _unavailable()
    return _submit(order, _candidates(order, profile, rules), profile, frozenset()).receipt()


# END_CONTRACT: price_group


def price_store(
    row: StoreBasketTotal,
    *,
    profile: ShopperProfile | None = None,
    rules: Sequence[BasketPromotionRule] = (),
) -> BasketPricing:
    """Read the untrimmed matched checkout. A legacy aggregate alone cannot prove SKU eligibility."""
    if not row.item_offers:
        validate_promotion_rules(rules)
        return BasketPricing(
            source=row.source,
            store_key=row.store_key,
            regular_total_rub=None,
            base_total_rub=row.total_rub,
            total_rub=row.total_rub,
            warnings=["item_offers_unavailable: no promotion applied"] if profile is not None else [],
        )
    result = price_group(row.item_offers, profile=profile, rules=rules)
    if (
        (result.source, result.store_key) != (row.source, row.store_key)
        or (row.total_rub is not None and row.total_rub != result.base_total_rub)
        or (row.matched_items and set(row.matched_items) != set(row.item_offers))
        or (row.item_prices_rub and row.item_prices_rub != {q: ref.checkout_rub for q, ref in row.item_offers.items()})
    ):
        return _unavailable()
    return result


def promotion_total(
    offers: Mapping[str, BasketOfferRef],
    *,
    profile: ShopperProfile | None = None,
    rules: Sequence[BasketPromotionRule] = (),
) -> float | None:
    """Cost-only hook for the delivery planner; rerun price_group to explain the selected assignment."""
    return price_group(offers, profile=profile, rules=rules).total_rub


# END_BLOCK_PUBLIC_HOOKS
