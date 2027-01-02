"""Local shopper capabilities and evidence for one confirmed set of promotion terms.

START_MODULE_CONTRACT
PURPOSE: Separate buyer entitlement, transaction conditions, compatibility and actual cash paid.
SCOPE: Strict, bounded domain data only. Never accept credentials, send a profile or persist it.
DEPENDS: Pydantic; stdlib collections.abc, dataclasses, decimal, typing.
LINKS: M-GROCERY-PRICING; M-BASKET-PROMOTIONS; R-GROCERY-PRICING.profile; R-BASKET-PROMOTIONS.safety;
       R-NO-FABRICATION; R-INPUT-TRUST.
END_MODULE_CONTRACT
START_MODULE_MAP
  ShopperProfile: Capabilities, not card numbers, tokens or account identifiers.
  OfferPromotion / BasketPromotionRule / PromotionGroup: Complete and incomplete terms, scoped by the caller.
  OfferPricing / BasketPricing / BasketPromotionApplication: Alternative checkout, not a sticker-price edit.
  check_entitlement / assess: Evaluate the buyer and checkout independently. Unknown never qualifies.
  Candidate: An internal standalone alternative; no saving reported until selected.
END_MODULE_MAP
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

MAX_UNITS = 1_000_000
MAX_OFFER_PROMOTIONS = 8
MAX_BASKET_RULES = 12

Eligibility = Literal["eligible", "not_eligible", "unknown"]
Stackability = Literal["stackable", "exclusive", "unknown"]
LoyaltyProgram = Literal[
    "x5_club",
    "magnit_plus",
    "auchan_card",
    "lenta_card",
    "globus_card",
    "vkusomania",
    "dixy_club",
    "vkusvill_card",
    "kns_club",
    "on_club",
    "m_club",
]
Subscription = Literal["yandex_plus"]
PaymentMethod = Literal["yandex_pay", "wb_wallet", "ozon_card"]
OfferKind = Literal[
    "loyalty", "subscription", "payment", "first_order", "multi_buy", "wholesale", "conditional", "bonus", "cashback"
]
BasketKind = Literal["multi_buy", "mix_match", "bundle", "threshold", "free_item", "coupon"]
Source = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
RuleId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$")]
NativeId = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]
Count = Annotated[int, Field(ge=1, le=MAX_UNITS)]


# START_BLOCK_EVIDENCE
def kopecks(value: float | None) -> int | None:
    """No coercion, sub-kopeck thresholds or round-down wins. Inputs must be positive RUB."""
    if not isinstance(value, (float, int)) or isinstance(value, bool) or not 0 < value <= 1e12:
        return None
    scaled = Decimal(str(value)) * 100
    return int(scaled) if scaled == scaled.to_integral_value() else None


def _hundredths(value: float) -> float:
    if kopecks(value) is None:
        raise ValueError("expected a positive number with at most two decimal places")
    return value


Money = Annotated[float, Field(gt=0, le=1e12), AfterValidator(_hundredths)]


class _Evidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True)


class ShopperProfile(_Evidence):
    """A missing list means unknown; an explicit list (even empty) specifies all available capabilities."""

    loyalty_programs: list[LoyaltyProgram] | None = Field(
        default=None, max_length=16, description="Available loyalty programs, never card numbers."
    )
    subscriptions: list[Subscription] | None = Field(
        default=None, max_length=8, description="Active memberships, not payment methods."
    )
    payment_methods: list[PaymentMethod] | None = Field(
        default=None, max_length=8, description="Available payment options by name only."
    )
    first_order_eligible: dict[Source, bool] = Field(
        default_factory=dict,
        max_length=64,
        description="First-order eligibility by canonical source; omitted sources are unknown.",
    )
    existing_customer: dict[Source, bool] = Field(
        default_factory=dict,
        max_length=64,
        description="Existing (true) or new (false) customer by source, independent of first-order eligibility.",
    )


class PromotionTerms(_Evidence):
    """The cited conditions must be complete, not merely plausible; disabled unless confirmed."""

    promotion_id: RuleId = Field(description="Public rule identifier, not a coupon value.")
    confirmed: bool = Field(
        default=False, description="True only for a documented cash price with all prerequisites known."
    )
    loyalty_program: LoyaltyProgram | None = None
    subscription: Subscription | None = None
    payment_method: PaymentMethod | None = None
    customer: Literal["first_order", "new", "existing"] | None = None
    min_spend_rub: Money | None = Field(
        default=None, description="Minimum eligible merchandise spend, excluding delivery."
    )
    spend_basis: Literal["regular", "after_discounts", "unknown"] = Field(
        default="unknown", description="Threshold and percentage basis when combined with other discounts."
    )
    stackability: Stackability = Field(default="unknown", description="Only explicitly stackable rules may combine.")
    excludes: list[RuleId] = Field(
        default_factory=list, max_length=16, description="Other rule IDs explicitly excluded by this rule."
    )
    priority: int = Field(
        default=0,
        ge=0,
        le=1000,
        description="Higher explicit precedence overrides conflicting lower priorities; zero means no precedence.",
    )

    @model_validator(mode="after")
    def _no_self_exclusion(self) -> Self:
        if self.promotion_id in self.excludes:
            raise ValueError("a promotion cannot exclude itself")
        return self


class OfferPromotion(PromotionTerms):
    """Per-pack evidence attached to exactly one offer; a tier is not a fixed-price group."""

    kind: OfferKind
    origin: tuple[str, str, str, str] | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Internal native quote binding: source, storefront, product and sellable variant.",
    )
    unit_price_rub: Money | None = Field(
        default=None, description="Cash per eligible pack; never points or a struck price."
    )
    min_qty: Count | None = Field(
        default=None, description="Minimum packs of this exact SKU, not pieces inside one pack."
    )
    max_units: Count | None = Field(
        default=None, description="Maximum packs receiving this rate, independent of minimum purchase."
    )

    @model_validator(mode="after")
    def _validate_tier(self) -> Self:
        if self.kind in ("multi_buy", "wholesale") and self.min_qty == 1:
            raise ValueError("a multi-buy minimum must be at least two packs")
        if self.kind == "first_order" and self.customer not in (None, "first_order"):
            raise ValueError("first-order eligibility must not be replaced by customer status")
        return self


class PromotionProduct(_Evidence):
    product_id: NativeId
    variant_id: str = Field(
        default="", max_length=256, pattern=r"^\S*$", description="Exact sellable variant; empty is not a wildcard."
    )


class PromotionGroup(_Evidence):
    """One required pool per application. Separate selectors express e.g. two A and one B."""

    quantity: Count = 1
    products: list[PromotionProduct] = Field(default_factory=list, max_length=32)
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"\S",
        description="Exact source category, not a title keyword.",
    )

    @model_validator(mode="after")
    def _one_selector(self) -> Self:
        if bool(self.products) == bool(self.category):
            raise ValueError("choose either specific SKUs or a named category")
        if len({(p.product_id, p.variant_id) for p in self.products}) != len(self.products):
            raise ValueError("specify repeated units by quantity, not by repeating a SKU")
        return self


class BasketPromotionRule(PromotionTerms):
    """An exact storefront rule. A fixed price is for the entire combination, never each item."""

    source: Source
    store_key: NativeId = Field(description="Exact source-local checkout, never a chain or wildcard.")
    kind: BasketKind
    groups: list[PromotionGroup] = Field(default_factory=list, max_length=15)
    selection: Literal["unknown", "cheapest", "most_expensive"] = Field(
        default="unknown", description="Store rule for excess eligible units of unequal price."
    )
    bundle_price_rub: Money | None = Field(default=None, description="Price of one full set.")
    discount_rub: Money | None = Field(default=None, description="Amount off one full set or the order.")
    percent_off: Annotated[float, Field(gt=0, lt=100), AfterValidator(_hundredths)] | None = Field(
        default=None, description="Percentage off the eligible subtotal; discount rounds half up to kopecks."
    )
    max_applications: int = Field(
        default=1, ge=1, le=1000, description="Complete sets per order; do not repeat without evidence."
    )
    max_discount_rub: Money | None = Field(
        default=None, description="Maximum cash reduction from this rule across the order."
    )
    coupon_eligible: bool | None = Field(
        default=None, description="Explicit applicability of this public coupon rule, never a code or token."
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        count = sum(g.quantity for g in self.groups)
        benefit_count = sum(x is not None for x in (self.discount_rub, self.bundle_price_rub, self.percent_off))
        if self.kind == "free_item":
            if count != 1 or benefit_count or self.max_discount_rub is not None:
                raise ValueError("a free item requires exactly one target and no other benefit")
        elif benefit_count != 1:
            raise ValueError("specify one fixed price, amount off or percentage")
        if self.kind in ("threshold", "coupon") and (count or self.bundle_price_rub is not None):
            raise ValueError("order-wide discounts do not price a group")
        if self.kind in ("threshold", "free_item") and self.min_spend_rub is None:
            raise ValueError("a positive threshold is required")
        if self.kind != "coupon" and self.coupon_eligible is not None:
            raise ValueError("coupon eligibility belongs to one coupon rule")
        if self.kind in ("multi_buy", "bundle", "mix_match"):
            if not 2 <= count <= MAX_UNITS:
                raise ValueError("a combination requires at least two sale units")
            if self.kind == "multi_buy" and (len(self.groups) != 1 or len(self.groups[0].products) != 1):
                raise ValueError("multi-buy requires a single SKU; use mix_match for a pool")
        elif self.max_applications != 1:
            raise ValueError("order thresholds, gifts and coupons apply at most once")
        return self


# END_BLOCK_EVIDENCE


# START_BLOCK_RESULTS
class PromotionParticipant(BaseModel):
    """Identify units without assigning any fraction of a group reduction to one SKU."""

    product_id: str
    variant_id: str = ""
    sale_units: int


class ExtraPurchase(PromotionParticipant):
    unit: str = Field(description="Requested unit, or package when only the number of packs is known.")
    surplus: float = Field(description="Total excess over the original request after buying the extra packs.")


class BasketPromotionApplication(BaseModel):
    """Eligibility is distinct from selection. Unapplied alternatives never contribute a saving."""

    promotion_id: str
    kind: OfferKind | BasketKind
    participants: list[PromotionParticipant]
    shopper_eligibility: Eligibility = Field(description="Do the supplied capabilities meet the buyer restrictions?")
    conditions_status: Eligibility = Field(description="Are all transaction conditions satisfied with evidence?")
    eligibility: Eligibility = Field(
        description="Buyer and transaction combined, before compatibility or price comparison."
    )
    stackability: Stackability
    met_conditions: list[str]
    reasons: list[str] = Field(
        description="Unmet or unknown conditions, or why a qualified alternative was passed over."
    )
    basis: str = Field(description="Scope and calculation behind the quoted benefit.")
    required_quantity: int | None = None
    required_spend_rub: float | None = None
    spend_shortfall_rub: float | None = Field(
        default=None, description="Gap to a known spend threshold; not the cost of any particular product."
    )
    conditional_price_rub: float | None = Field(
        default=None, description="Offered price per eligible pack or complete set, even if not yet qualified."
    )
    applied: bool = False
    application_count: int = 0
    discount_rub: float | None = Field(
        default=None, description="Cash actually removed by this rule, never projected savings or points."
    )
    total_rub: float | None = Field(
        default=None, description="Participating subtotal after this application, not an allocated unit price."
    )
    extra_purchases: list[ExtraPurchase] = Field(default_factory=list)
    qualifying_total_rub: float | None = Field(
        default=None,
        description="Separate single-rule merchandise amount with extra packs, before fees; not a delivered total or ranking input.",
    )
    additional_spend_rub: float | None = Field(
        default=None,
        description="Additional merchandise spend only, including lost discounts. Delivery fees and minimums must be recalculated.",
    )


class OfferPricing(BaseModel):
    regular_price_rub: float | None = Field(description="Original everyday price per pack.")
    quantity: int = Field(description="Whole sale units being considered.")
    effective_price_rub: float | None = Field(
        description="Actual uniform pack price, null for unpriced or mixed-rate quantities."
    )
    total_rub: float | None = Field(description="Cash for the requested number of packs only.")
    savings_rub: float | None = Field(description="Positive order savings against everyday prices, otherwise null.")
    applications: list[BasketPromotionApplication] = Field(default_factory=list)


class BasketPricing(BaseModel):
    source: str
    store_key: str
    regular_total_rub: float | None = Field(description="Sum before any conditional reductions.")
    base_total_rub: float | None = Field(description="Original quoted checkout, including any existing online tiers.")
    total_rub: float | None = Field(
        description="Selected merchandise checkout for this exact group, excluding delivery."
    )
    savings_rub: float | None = Field(
        default=None, description="Positive difference against the regular total, otherwise null."
    )
    applications: list[BasketPromotionApplication] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# END_BLOCK_RESULTS


# START_BLOCK_QUALIFICATION
Fact = tuple[str, bool | None]


@dataclass(frozen=True, slots=True)
class Qualification:
    status: Eligibility
    met: list[str]
    reasons: list[str]


def _qualify(facts: Iterable[Fact]) -> Qualification:
    status: Eligibility = "eligible"
    met, reasons = [], []
    for label, fact in facts:
        if fact is True:
            met.append(label)
        elif fact is False:
            status = "not_eligible"
            reasons.append(f"not_met:{label}")
        else:
            if status != "not_eligible":
                status = "unknown"
            reasons.append(f"unknown:{label}")
    return Qualification(status, met, reasons)


# START_CONTRACT: check_entitlement
# PURPOSE: Never infer a card, subscription, new-customer status or payment method from another fact.
# INPUTS: Exact source, declared requirements, request-local shopper capabilities.
# OUTPUTS: Tri-state buyer qualification and reasons, independent of quantity or store policy.
# SIDE_EFFECTS: None.
def check_entitlement(
    source: str, term: OfferPromotion | BasketPromotionRule, profile: ShopperProfile
) -> Qualification:
    checks: list[Fact] = []
    for kind, needed, available in (
        ("loyalty", term.loyalty_program, profile.loyalty_programs),
        ("subscription", term.subscription, profile.subscriptions),
        ("payment", term.payment_method, profile.payment_methods),
    ):
        if needed is not None:
            checks.append((f"{kind}:{needed}", None if available is None else needed in available))
        elif term.kind == kind:
            checks.append((kind, None))
    if term.kind == "first_order" or term.customer == "first_order":
        # A known returning customer rules out this claim, even if the submitted flags conflict.
        right = False if profile.existing_customer.get(source) is True else profile.first_order_eligible.get(source)
        checks.append((f"first_order:{source}", right))
    if term.customer in ("new", "existing"):
        existing = profile.existing_customer.get(source)
        checks.append(
            (f"{term.customer}:{source}", None if existing is None else existing == (term.customer == "existing"))
        )
    if isinstance(term, BasketPromotionRule) and term.kind == "coupon":
        checks.append(("coupon", term.coupon_eligible))
    if term.kind == "conditional" and not term.confirmed and not checks:
        checks.append(("buyer_terms", None))
    return _qualify(checks)


# END_CONTRACT: check_entitlement


def assess(
    source: str,
    term: OfferPromotion | BasketPromotionRule,
    profile: ShopperProfile,
    *,
    facts: list[Fact],
    participants: list[PromotionParticipant],
    spend: int | None,
    required_quantity: int | None,
    basis: str,
) -> BasketPromotionApplication:
    """Evaluate a standalone offer. A compatible combination may need a second spend check."""
    buyer = check_entitlement(source, term, profile)
    checks: list[Fact] = [("complete_terms", True if term.confirmed else None), *facts]
    target = kopecks(term.min_spend_rub)
    if target is not None:
        checks.append(("min_spend", spend >= target if spend is not None else None))
    conditions = _qualify(checks)
    if isinstance(term, OfferPromotion):
        price = None if term.kind in ("bonus", "cashback") else term.unit_price_rub
    else:
        price = term.bundle_price_rub
    statuses = (buyer.status, conditions.status)
    status: Eligibility = (
        "not_eligible" if "not_eligible" in statuses else "unknown" if "unknown" in statuses else "eligible"
    )
    return BasketPromotionApplication(
        promotion_id=term.promotion_id,
        kind=term.kind,
        participants=participants,
        basis=basis,
        shopper_eligibility=buyer.status,
        conditions_status=conditions.status,
        eligibility=status,
        stackability=term.stackability,
        met_conditions=buyer.met + conditions.met,
        reasons=buyer.reasons + conditions.reasons,
        required_quantity=required_quantity,
        required_spend_rub=term.min_spend_rub,
        spend_shortfall_rub=(target - spend) / 100
        if target is not None and spend is not None and spend < target
        else None,
        conditional_price_rub=price,
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """Standalone reduction in integer kopecks. Basket benefits can be recomputed at actual spend."""

    term: OfferPromotion | BasketPromotionRule
    record: BasketPromotionApplication
    subtotal: int
    discount: int
    count: int = 1
    qualifying_cost: int | None = None

    @property
    def eligible(self) -> bool:
        return self.record.eligibility == "eligible" and self.discount > 0

    def applied(self) -> BasketPromotionApplication:
        return self.record.model_copy(
            update={
                "applied": True,
                "application_count": self.count,
                "discount_rub": self.discount / 100,
                "total_rub": (self.subtotal - self.discount) / 100,
            }
        )

    def declined(self, paid: int | None, reason: str) -> BasketPromotionApplication:
        record = self.record
        if self.qualifying_cost is not None and paid is not None:
            return record.model_copy(
                update={
                    "basis": f"{record.basis}:merchandise_only",
                    "qualifying_total_rub": self.qualifying_cost / 100,
                    "additional_spend_rub": max(0, self.qualifying_cost - paid) / 100,
                }
            )
        if record.reasons:
            return record
        return record.model_copy(update={"reasons": [reason if self.discount > 0 else "no_savings"]})


# END_BLOCK_QUALIFICATION
