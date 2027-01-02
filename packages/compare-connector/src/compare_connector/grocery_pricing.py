"""Price one exact SKU without touching the regular comparison or assuming a shopper capability.

START_MODULE_CONTRACT
PURPOSE: Normalize native weight terms and explain when a conditional cash rate applies to a pack purchase.
SCOPE: Pure, read-only domain inputs. No text scraping, account lookup, currency conversion or persistence.
DEPENDS: conditional_summary, models_output, promotion_rules, unit_price; stdlib collections.abc, dataclasses, decimal, math, re.
LINKS: M-GROCERY-PRICING; M-COMPARE-CONDITIONAL-SUMMARY; R-GROCERY-PRICING.offer; R-GROCERY-PRICING.profile;
       R-COMPARE-GROCERY-DEALS.roles; R-COMPARE-CONDITIONAL-PRICE; R-YANDEX-PAY-WORDING; R-NO-FABRICATION.
       M-ADAPTERS-GROCERY; M-COMPARE-FRESHNESS; M-COMPARE-UNIT-PRICE; R-COMPARE-BASKET.lines; R-OFFER-FRESHNESS.verification.
KEYWORDS: Х5 Клуб, combined minimum, coupon suffix, pack stock, selling quantum.
END_MODULE_CONTRACT
START_MODULE_MAP
  native_weight_terms: Distinguish per-step quotes from per-kg rates and preserve native stock units.
  native_scope: Recover only supported complete native qualifiers; no deduction from matching numbers.
  x5_card_condition: Decode the complete card and optional pack minimum for both checkout and deal discovery.
  native_promotions: Interpret only existing typed price roles or named, source-specific condition fields.
  rechecked_promotions: Reconfirm individual native prerequisites without replacing the observed price.
  Pack / pack_candidates: The same unit, stock, minimum and surplus arithmetic for an offer or a checkout.
  price_offer: Opt-in, explainable alternative; one pack price replaces another, never adds to it.
END_MODULE_MAP
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from compare_connector.conditional_summary import summarize_conditional_savings
from compare_connector.models_output import MarketOffer, SaleTerms
from compare_connector.promotion_rules import (
    MAX_OFFER_PROMOTIONS,
    MAX_UNITS,
    Candidate,
    ExtraPurchase,
    Fact,
    LoyaltyProgram,
    OfferPricing,
    OfferPromotion,
    PromotionParticipant,
    ShopperProfile,
    assess,
    kopecks,
)
from compare_connector.unit_price import extract_quantities

# START_BLOCK_NATIVE_TERMS
# These connectors give card_price_rub a single named loyalty meaning. VkusVill mixes different
# programs there and X5 also puts multi-buy and basket deals there; neither is a generic card.
_CARDS: dict[str, LoyaltyProgram] = {
    "magnit": "magnit_plus",
    "globus": "globus_card",
    "lenta": "lenta_card",
    "auchan": "auchan_card",
    "av": "vkusomania",
    "dixy": "dixy_club",
}
_VARIABLE_UNITS = ("per_kg", "per_pack", "per_100g", "кг", "1 кг", "100 г", "л")


def native_weight_terms(
    source: str, read: Callable[[str], object], *, available: float | None = None, category: str = ""
) -> SaleTerms | None:
    """Normalize the same native fields for a search row and its card. None means no weight basis reported."""

    def measure(key: str) -> float | None:
        value = read(key)
        if (type(value) is int or type(value) is float) and 0 < value <= 1e12:
            return value
        return None

    unit = read("price_unit")
    if source == "auchan" and unit == "per_kg":
        step = measure("basket_step")
        return SaleTerms(basis="weight_step", step_kg=step, available=available, stock_step=step, category=category)
    if source == "metro" and unit == "per_pack":
        step = measure("pack_size")
        return SaleTerms(basis="weighed_pack", step_kg=step, available=available, stock_step=step)
    if read("is_weighted") is True:
        if source in ("magnit", "lenta") and (grams := measure("weight_g")) is not None:
            step = grams / 1000
            # Lenta can fill weight_g from net weight even when its selling unit states no quantity.
            if source == "lenta" and extract_quantities(read("unit")) != {"kg": step}:
                return SaleTerms(basis="weight_step")
            # Magnit counts stock in grams; Lenta and Eda count sale units.
            return SaleTerms(
                basis="weighed_pack", step_kg=step, available=available, stock_step=grams if source == "magnit" else 1
            )
        if source == "yandex_eda" and (amount := measure("pack_amount")) is not None:
            pack_unit = read("pack_unit")
            if pack_unit in ("g", "kg"):
                step = amount / 1000 if pack_unit == "g" else amount
                return SaleTerms(basis="weighed_pack", step_kg=step, available=available)
    elif read("package_type") != "weight" and unit not in _VARIABLE_UNITS:
        return None
    # A weight flag or a rate denominator alone establishes neither a fixed pack nor an order increment.
    return SaleTerms(basis="weight_step")


def native_scope(source: str, row: object) -> str | None:
    """Do not turn a lost combined qualifier or a collapsed subscription field into a card rate."""
    if source not in ("globus", "lenta"):
        return None
    scope = getattr(row, "promotion_scope", None)
    if isinstance(scope, str) and scope in {"card", "quantity", "card_and_quantity", "unknown"}:
        return scope
    return "unknown"


def x5_card_condition(label: str | None) -> tuple[bool, int | None]:
    """Require the whole card label. An unknown suffix or invalid minimum is not a card-only rate."""
    if not isinstance(label, str) or len(label) > 250:
        return False, None
    match = re.fullmatch(r"(?:по карте )?[хx]5 клуб(?:; от ([1-9][0-9]{0,6}) шт)?", " ".join(label.casefold().split()))
    if not match:
        return False, None
    minimum = int(match[1]) if match[1] else None
    if minimum is not None and not 2 <= minimum <= MAX_UNITS:
        return False, None
    return True, minimum


def _card(source: str, amount: float, condition: str | None) -> OfferPromotion:
    if source in ("pyaterochka", "perekrestok"):
        club, minimum = x5_card_condition(condition)
        program: LoyaltyProgram | None = "x5_club" if club else None
    else:
        badge = (condition or "").strip().casefold() if condition is None or isinstance(condition, str) else "unknown"
        program = _CARDS.get(source) if not badge or badge == "по карте" else None
        minimum = None
    return OfferPromotion(
        promotion_id="native:card",
        kind="loyalty" if program else "conditional",
        unit_price_rub=amount,
        min_qty=minimum,
        loyalty_program=program,
        confirmed=program is not None,
    )


def _unique(terms: Sequence[OfferPromotion]) -> tuple[OfferPromotion, ...]:
    """Conflicting quotes for one rule are not a license to take the lower price."""
    by_id: dict[str, OfferPromotion] = {}
    for term in terms:
        if not isinstance(term, OfferPromotion):
            raise ValueError("expected typed per-offer promotion evidence")
        old = by_id.setdefault(term.promotion_id, term)
        if old != term:
            by_id[term.promotion_id] = OfferPromotion(promotion_id=term.promotion_id, kind="conditional")
    if len(by_id) > MAX_OFFER_PROMOTIONS:
        raise ValueError("too many distinct conditions for one offer")
    return tuple(by_id[key] for key in sorted(by_id))


def attached_promotions(offer: object) -> tuple[OfferPromotion, ...]:
    """Old offer references have no retained conditions. Never reconstruct them from warnings."""
    terms = getattr(offer, "promotions", ())
    if (
        not isinstance(terms, (tuple, list))
        or len(terms) > MAX_OFFER_PROMOTIONS
        or not all(isinstance(term, OfferPromotion) for term in terms)
    ):
        raise ValueError("expected bounded per-offer promotion evidence")
    return _unique(terms)


# START_CONTRACT: native_promotions
# PURPOSE: Carry separately exposed cash evidence through the adapter. A low native number alone is not proof.
# INPUTS: MarketOffer plus optional original, typed search-item fields for the same SKU and selling unit.
# OUTPUTS: Bounded pack terms. Ambiguous conditions (including Plus/Pay on Lavka and Eda) are unconfirmed.
# SIDE_EFFECTS: None.
def native_promotions(
    offer: MarketOffer,
    *,
    card_price_rub: float | None = None,
    promo_condition: str | None = None,
    promotion_scope: str | None = None,
    wholesale_price_rub: float | None = None,
    wholesale_min_qty: int | None = None,
    first_order_price_rub: float | None = None,
) -> tuple[OfferPromotion, ...]:
    source = offer.source
    terms: list[OfferPromotion] = []
    if offer.currency != "rub" or offer.in_stock is False or _customs(offer):
        return ()
    combined = source == "globus" and promotion_scope == "card_and_quantity"
    if promotion_scope is None and source in ("globus", "lenta") and card_price_rub and wholesale_price_rub:
        promotion_scope = "unknown"
    card_condition = promo_condition if promotion_scope in (None, "card") else "unknown"
    if not combined and card_price_rub is not None and kopecks(card_price_rub):
        terms.append(_card(source, card_price_rub, card_condition))
    if kopecks(first_order_price_rub):
        terms.append(
            OfferPromotion(
                promotion_id="native:first_order",
                kind="first_order",
                unit_price_rub=first_order_price_rub,
                confirmed=source == "lavka",
            )
        )
    if kopecks(wholesale_price_rub):
        minimum = wholesale_min_qty if type(wholesale_min_qty) is int and 2 <= wholesale_min_qty <= MAX_UNITS else None
        terms.append(
            OfferPromotion(
                promotion_id="native:wholesale",
                kind="wholesale",
                unit_price_rub=wholesale_price_rub,
                min_qty=minimum,
                loyalty_program="globus_card" if combined else None,
                confirmed=source in ("globus", "lenta")
                and minimum is not None
                and (
                    promotion_scope in (None, "quantity")
                    or (combined and card_price_rub in (None, wholesale_price_rub))
                ),
            )
        )
    for price in summarize_conditional_savings([offer]).all_conditional_offers:
        amount, kind = price.conditional_price_rub, price.price_kind
        if not kopecks(amount):
            continue
        if kind in ("subscription", "yandex_pay") and source == "yandex_market":
            # This field retained its historical name. The audited price requires payment with Pay.
            term = OfferPromotion(
                promotion_id="native:pay",
                kind="payment",
                unit_price_rub=amount,
                payment_method="yandex_pay",
                confirmed=True,
            )
        elif kind in ("wallet", "wb_wallet") and source == "wildberries":
            term = OfferPromotion(
                promotion_id="native:wallet",
                kind="payment",
                unit_price_rub=amount,
                payment_method="wb_wallet",
                confirmed=True,
            )
        elif kind in ("card", "ozon_card") and source == "ozon":
            term = OfferPromotion(
                promotion_id="native:ozon_card",
                kind="payment",
                unit_price_rub=amount,
                payment_method="ozon_card",
                confirmed=True,
            )
        elif kind == "card":
            if combined:
                continue
            term = _card(source, amount, card_condition)
        elif kind == "first_order" and source == "lavka":
            term = OfferPromotion(
                promotion_id="native:first_order", kind="first_order", unit_price_rub=amount, confirmed=True
            )
        elif kind == "bonus":
            term = OfferPromotion(promotion_id="native:bonus", kind="bonus")
        else:
            term = OfferPromotion(promotion_id=f"native:{kind}", kind="conditional", unit_price_rub=amount)
        terms.append(term)
    origin = (source, offer.store_key, offer.product_id, offer.variant_id)
    return tuple(term.model_copy(update={"origin": origin}) for term in _unique(terms))


# END_CONTRACT: native_promotions


def rechecked_promotions(
    offer: MarketOffer,
    record: Mapping[str, Any],
    scope: str | None,
) -> tuple[tuple[OfferPromotion, ...], bool]:
    """Do not certify a search condition by matching only the ordinary price or the amount off."""
    attached = attached_promotions(offer)
    ids = {term.promotion_id for term in attached}
    original = (*attached, *(term for term in native_promotions(offer) if term.promotion_id not in ids))
    if not original:
        return (), False
    # Remove all old conditional amounts from the projection. Retain their original IDs below
    # so the shelf and checkout cannot silently reconstruct unverified terms from price_native.
    projected = offer.model_copy(
        update={
            "price_native": offer.price_rub,
            "price_with_subscription_rub": record.get("price_with_plus") if offer.source == "yandex_market" else None,
        }
    )
    matched = (
        native_promotions(
            projected,
            card_price_rub=record.get("card_price_rub"),
            promotion_scope=scope,
            promo_condition=record.get("promo_condition"),
            wholesale_price_rub=record.get("wholesale_price_rub"),
            wholesale_min_qty=record.get("wholesale_min_qty"),
            first_order_price_rub=record.get("first_order_price_rub"),
        )
        if record and (offer.store_key or offer.source == "yandex_market")
        else ()
    )
    result = tuple(
        t if not t.confirmed or t in matched else t.model_copy(update={"confirmed": False}) for t in original
    )
    return result, result != original


# END_BLOCK_NATIVE_TERMS


# START_BLOCK_PACK_QUOTES
@dataclass(frozen=True, slots=True)
class Pack:
    """One SKU after combining identical references. Quantities count sale units, never inner pieces."""

    product_id: str
    variant_id: str
    units: int
    price: int | None  # kopecks per fixed pack, never a weight rate
    available: int | None
    in_stock: bool | None
    promotions: tuple[OfferPromotion, ...]
    store_key: str
    category: str = ""
    unit: str = "package"
    pack_size: float = 1
    surplus: float = 0

    @property
    def key(self) -> tuple[str, str]:
        return self.product_id, self.variant_id

    @property
    def stock(self) -> bool | None:
        if self.in_stock is False or (self.available is not None and self.available < self.units):
            return False
        if self.units > 1 and self.available is None:
            return None
        return self.in_stock

    def participant(self, units: int) -> PromotionParticipant:
        return PromotionParticipant(product_id=self.product_id, variant_id=self.variant_id, sale_units=units)

    def extra(self, units: int) -> ExtraPurchase | None:
        if self.stock is not True or self.available is None or self.units + units > self.available:
            return None
        surplus = Decimal(str(self.surplus)) + units * Decimal(str(self.pack_size))
        return ExtraPurchase(
            product_id=self.product_id,
            variant_id=self.variant_id,
            sale_units=units,
            unit=self.unit,
            surplus=float(surplus),
        )


def pack_candidates(
    source: str,
    pack: Pack,
    profile: ShopperProfile,
    *,
    spend: int | None,
    standalone: bool = False,
) -> list[Candidate]:
    """Per-unit replacements never stack on the same pack, even with another conditional rate."""
    choices = []
    for term in pack.promotions:
        tier = term.kind in ("multi_buy", "wholesale")
        minimum = term.min_qty if tier else term.min_qty or 1
        covered = min(pack.units, term.max_units or pack.units)
        rate = kopecks(term.unit_price_rub)
        cash = term.kind not in ("bonus", "cashback")
        facts: list[Fact] = [
            ("cash", cash),
            ("fixed_pack", True if pack.price is not None else None),
            ("sku", True if source and pack.product_id else None),
            ("offer_scope", term.origin is None or term.origin == (source, pack.store_key, *pack.key)),
            ("stock", pack.stock),
            ("unit_price", True if rate is not None else None),
        ]
        record = assess(
            source,
            term,
            profile,
            facts=[*facts, ("min_qty", pack.units >= minimum if minimum is not None else None)],
            participants=[pack.participant(covered)],
            spend=spend,
            required_quantity=minimum,
            basis="per_pack" if cash else "non_cash",
        )
        subtotal = covered * pack.price if pack.price is not None else 0
        discount = subtotal - covered * rate if rate is not None else 0
        # An alternative with extra purchases is informational. Never silently change the order,
        # assume stock for the extras, or compare the lower unit price to a whole checkout.
        qualifying_cost = None
        if (
            minimum
            and pack.units < minimum
            and pack.price
            and rate
            and rate < pack.price
            and term.confirmed
            and record.shopper_eligibility == "eligible"
            and all(value for _, value in facts)
        ):
            extra = pack.extra(minimum - pack.units)
            extra_cost = (minimum - pack.units) * pack.price
            target = kopecks(term.min_spend_rub)
            regular = pack.price * pack.units if standalone and target is None else spend
            if extra is not None and regular is not None and regular + extra_cost >= (target or 0):
                qualified = min(minimum, term.max_units or minimum)
                qualifying_cost = regular + extra_cost - qualified * (pack.price - rate)
                record.extra_purchases = [extra]
        choices.append(Candidate(term, record, subtotal, discount, qualifying_cost=qualifying_cost))
    return choices


def _customs(offer: MarketOffer) -> bool:
    return offer.customs_duty_rub is not None or offer.landed_price_rub is not None or bool(offer.customs_regime)


def _available(offer: MarketOffer, *, include_listing_limit: bool = False) -> int | None:
    """Convert to whole sale units. Include an unconfirmed limit only to reject excess demand."""
    terms = offer.sale_terms
    stock = terms.stock_bound if include_listing_limit else terms.available
    step = terms.stock_step
    if stock is None:
        return None
    if (
        isinstance(stock, bool)
        or isinstance(step, bool)
        or not math.isfinite(stock)
        or stock < 0
        or not step
        or not math.isfinite(step)
        or step < 0
    ):
        return None
    return int(Decimal(str(stock)) / Decimal(str(step)))


# START_CONTRACT: price_offer
# PURPOSE: Calculate one alternative checkout from independently supported per-pack rates.
# INPUTS: Normalized MarketOffer, optional profile, whole pack count and optional terms for this SKU.
# OUTPUTS: Unmodified everyday price, selected rate, total, positive savings and reasons for each alternative.
# SIDE_EFFECTS: None; no threshold inferred from one line, no change to price_rub or ordinary ranking.
def price_offer(
    offer: MarketOffer,
    *,
    profile: ShopperProfile | None = None,
    quantity: int = 1,
    promotions: Sequence[OfferPromotion] = (),
) -> OfferPricing:
    if type(quantity) is not int or not 1 <= quantity <= MAX_UNITS:
        raise ValueError("expected a bounded whole pack count")
    if len(promotions) > MAX_OFFER_PROMOTIONS:
        raise ValueError("too many offer conditions")
    regular = (
        kopecks(offer.price_rub) if offer.currency == "rub" and offer.price_kind in (None, "", "regular") else None
    )
    limit = _available(offer, include_listing_limit=True)
    available = limit if offer.sale_terms.available is not None else None
    invalid_stock = offer.sale_terms.stock_bound is not None and limit is None
    if invalid_stock or offer.in_stock is False or (limit is not None and quantity > limit):
        regular = None
    base = quantity * regular if regular is not None else None
    result = OfferPricing(
        regular_price_rub=offer.price_rub if regular is not None else None,
        quantity=quantity,
        effective_price_rub=regular / 100 if regular is not None else None,
        total_rub=base / 100 if base is not None else None,
        savings_rub=None,
    )
    if profile is None:
        return result
    explicit = _unique((*attached_promotions(offer), *promotions))
    ids = {term.promotion_id for term in explicit}
    # Retained adapter terms include qualifiers which the ordinary price fields do not preserve.
    inferred = [term for term in native_promotions(offer) if term.promotion_id not in ids]
    pack = Pack(
        offer.product_id,
        offer.variant_id,
        quantity,
        regular if offer.sale_terms.basis == "pack" and not _customs(offer) else None,
        available,
        offer.in_stock,
        _unique((*explicit, *inferred)),
        offer.store_key,
    )
    choices = pack_candidates(offer.source, pack, profile, spend=None, standalone=True)
    best = min(
        (c for c in choices if c.eligible),
        key=lambda c: (-c.term.priority, -c.discount, c.term.promotion_id),
        default=None,
    )
    if best is not None and base is not None:
        base -= best.discount
        result.total_rub = base / 100
        result.savings_rub = best.discount / 100
        result.effective_price_rub = (
            best.record.conditional_price_rub if best.record.participants[0].sale_units == quantity else None
        )
    result.applications = [c.applied() if c is best else c.declined(base, "alternative_pack_price") for c in choices]
    return result


# END_CONTRACT: price_offer
# END_BLOCK_PACK_QUOTES
