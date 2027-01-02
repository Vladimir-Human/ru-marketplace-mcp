"""Strict request and bounded projections for the optional checkout comparison.

START_MODULE_CONTRACT
PURPOSE: Keep the profile request-local and distinguish selected SKU prices, merchandise and charged totals.
SCOPE: Pure validation and size bounds; no lookup, address, payment data, or user context in outputs.
DEPENDS: delivery, delivery_options, promotion_rules, basket_promotions (validation only); Pydantic, json.
LINKS: M-COMPARE-CHECKOUT; R-COMPARE-CHECKOUT.request; R-COMPARE-CHECKOUT.shelf; R-COMPARE-CHECKOUT.basket;
       R-COMPARE-CHECKOUT.budget; R-INTERFACE-GUARDS.output-size; R-INPUT-TRUST; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  CheckoutRequest / parse_checkout: Fail before dispatch, without echoing submitted settings.
  ShelfReport: Both ranks and the actual evidence on the same basket-independent unit.
  CheckoutReport: Per-store merchandise, best assigned orders and optional full-cost estimates.
  fit_shelf / fit_checkout: Remove only whole rows or detail lists with explicit omission counts.
END_MODULE_MAP
"""

from __future__ import annotations

import json
from typing import Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from compare_connector.delivery import DeliveryReport
from compare_connector.delivery_options import DeliveryOptions
from compare_connector.promotion_rules import (
    MAX_BASKET_RULES,
    BasketPromotionApplication,
    BasketPromotionRule,
    OfferPricing,
    ShopperProfile,
    Subscription,
)


# START_BLOCK_REQUEST
class CheckoutRequest(BaseModel):
    """One explicit scenario. A profile does not authorize any account access or storage."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    profile: ShopperProfile | None = Field(
        default=None, repr=False, description="Opt in to buyer prices; an empty profile asserts no rights."
    )
    rules: list[BasketPromotionRule] = Field(
        default_factory=list,
        max_length=MAX_BASKET_RULES,
        repr=False,
        description="Declared terms for exact storefronts, not fetched or verified here.",
    )
    delivery: DeliveryOptions | None = Field(
        default=None, repr=False, description="Branch tariffs and delivery constraints; omitted means merchandise only."
    )

    @model_validator(mode="after")
    def _supported(self) -> Self:
        # Deferred: response models also use the reports below, before the basket module exists.
        from compare_connector.basket_promotions import validate_promotion_rules

        if self.profile is None and (self.rules or self.delivery is None):
            raise ValueError("specify a profile for promotions or delivery options for a tariff comparison")
        validate_promotion_rules(self.rules)
        if self.delivery and self.profile and self.profile.subscriptions is not None:
            # Delivery may have additional carrier-only programs, but not override a denial
            # of an exact subscription within the shopper profile vocabulary.
            memberships = set(self.delivery.subscriptions)
            if memberships.intersection(get_args(Subscription)).difference(self.profile.subscriptions):
                raise ValueError("conflicting membership declarations")
            if len(memberships.union(self.profile.subscriptions)) > 8:
                raise ValueError("too many combined delivery subscriptions")
        return self


# START_CONTRACT: parse_checkout
# PURPOSE: Validate only the requested optional comparison, without changing the legacy request path.
# INPUTS: A checkout mapping, typed request or None; target tool and its comparison basis.
# OUTPUTS: Valid scenario, None for legacy calls, or a bounded ValueError before dispatch.
# SIDE_EFFECTS: None.
def parse_checkout(value: object, *, basket: bool, sort_by: str = "price") -> CheckoutRequest | None:
    if value is None:
        return None
    if sort_by != "price":
        raise ValueError("checkout compares cash amounts and requires sort_by=price")
    try:
        request = CheckoutRequest.model_validate(value)
    except ValueError:
        raise ValueError(
            "expected a checkout profile, valid branch rules with a profile, or exact delivery options"
        ) from None
    if not basket and (request.profile is None or request.delivery is not None or request.rules):
        raise ValueError("price comparisons accept only a shopper profile; use compare_basket for branch rules or fees")
    return request


# END_CONTRACT: parse_checkout
# END_BLOCK_REQUEST


# START_BLOCK_REPORTS
class ShelfOffer(OfferPricing):
    source: str
    store_key: str
    product_id: str
    variant_id: str
    in_stock: bool | None
    standard_rank: int = Field(description="One-based rank among comparable everyday prices in this scenario.")
    personalized_rank: int = Field(description="One-based rank in the same pool after eligible pack offers.")


class ShelfReport(BaseModel):
    complete: bool = Field(
        description="No known input or search gap for the compared shelf; not a guarantee of availability."
    )
    gaps: list[str]
    standard_price_rub: float | None
    personalized_price_rub: float | None
    savings_rub: float | None = Field(
        description="Positive improvement over the standard winner, not over the selected SKU, if comparable."
    )
    offers: list[ShelfOffer] = Field(
        description="Personalized order of comparable everyday RUB offers, preserving both ranks."
    )
    omitted: int = Field(default=0, description="Whole alternative rows omitted for size after ranking.")


class CheckoutLine(BaseModel):
    """One selected line before group reductions, which are never attributed to an arbitrary SKU."""

    line: int = Field(description="One-based position in the original request.")
    product_id: str
    variant_id: str
    title: str
    brand: str
    url: str
    in_stock: bool | None
    freshness: dict[str, str | bool | float | list[str] | None] | None = Field(
        default=None, description="Price and stock evidence on this selected SKU, not on the shelf winner."
    )
    price_rub: float = Field(description="Unchanged everyday sticker price or quoted weight rate.")
    package_quantity: float | None
    unit_price_unit: str | None
    available_sale_units: int | None
    regular_total_rub: float
    quoted_min_qty: int | None = Field(
        description="Minimum used in the online line quote, not evidence that a further discount stacks."
    )
    sale_units: int
    requested_quantity: float | None
    purchased_quantity: float | None
    unit: str | None
    surplus: float | None
    estimated: bool
    substitutions: list[str]
    line_total_rub: float = Field(
        description="Quantity quote before basket pricing, including any separately requested online tier."
    )


class CheckoutOrder(BaseModel):
    source: str
    store_key: str
    lines: list[CheckoutLine]
    base_goods_rub: float = Field(
        description="Baseline for these specific SKUs, not the best alternative standard basket."
    )
    goods_rub: float = Field(description="Merchandise after applicable rules and before any fees.")
    applications: list[BasketPromotionApplication]
    omitted_lines: int = 0
    omitted_applications: int = 0


class StoreCheckout(BaseModel):
    """Merchandise minima and separately optimized full totals can use different products."""

    source: str
    store_key: str
    complete_coverage: bool
    matched_lines: list[int]
    missing_lines: list[int]
    standard: CheckoutOrder | None = Field(description="Lowest standard merchandise cost over the matched lines only.")
    personalized: CheckoutOrder | None = Field(
        description="Lowest buyer merchandise cost over the same lines, when requested."
    )
    savings_rub: float | None = Field(description="Standard minus buyer merchandise for full, comparable orders only.")
    standard_total_rub: float | None = Field(
        description="Lowest full order including declared fees, not necessarily the cheapest goods basket."
    )
    personalized_total_rub: float | None
    net_savings_rub: float | None = Field(description="Signed standard minus buyer total after fees, when comparable.")


class CheckoutReport(BaseModel):
    """Independent opt-in scenario. Declared terms never establish a confirmed real-world checkout."""

    complete: bool = Field(description="Complete comparison over the retained candidates, not live verification.")
    cost_status: Literal["goods_only", "estimate", "partial", "unpriced"]
    gaps: list[str] = Field(description="Missing, uncertain or budget-limited evidence affecting checkout.")
    explanation: str
    stores: list[StoreCheckout]
    standard_goods_rub: float | None
    personalized_goods_rub: float | None
    goods_savings_rub: float | None = Field(
        description="Signed difference of the lowest comparable merchandise totals, ignoring fees and spend minimums for delivery."
    )
    standard_total_rub: float | None
    total_rub: float | None = Field(
        description="Lowest priced full assignment with all declared fees; null without a priced delivery comparison."
    )
    net_savings_rub: float | None = Field(
        description="Signed difference of the lowest full standard and buyer checkouts with fees, if comparable."
    )
    selected: list[CheckoutOrder] = Field(
        description="SKU choices for the first priced delivery plan, or the merchandise winner when fees were not requested."
    )
    delivery: DeliveryReport | None = Field(
        description="Ranked costs at the declared tariffs, using buyer terms only when requested."
    )
    standard_delivery: DeliveryReport | None = Field(
        description="Separate standard counterfactual when comparing buyer delivery costs."
    )
    omitted_stores: int = 0
    omitted_orders: int = 0
    omitted_plans: int = 0


# END_BLOCK_REPORTS


# START_BLOCK_SIZE
def _size(report: BaseModel) -> int:
    return len(json.dumps(report.model_dump(mode="json"), ensure_ascii=False))


def _prefix[T: BaseModel](header: BaseModel, rows: list[T], limit: int) -> list[T]:
    # The header reserves the maximum omitted count. Joining list elements adds comma and space.
    remaining = limit - _size(header)
    if remaining < 0:
        raise ValueError("checkout report limit too small even for the totals")
    for index, row in enumerate(rows):
        remaining -= _size(row) + (2 if index else 0)
        if remaining < 0:
            return rows[:index]
    return rows


def fit_shelf(report: ShelfReport, limit: int) -> ShelfReport:
    header = report.model_copy(update={"offers": [], "omitted": len(report.offers)})
    rows = _prefix(header, report.offers, limit)
    return report.model_copy(update={"offers": rows, "omitted": len(report.offers) - len(rows)})


def _plan_count(report: DeliveryReport) -> int:
    return len(report.plans) + int(report.unpriced is not None)


def fit_checkout(report: CheckoutReport, limit: int) -> CheckoutReport:
    """Protect the winning totals and evidence of gaps before adding repeated store alternatives."""
    result = report.model_copy(update={"stores": [], "omitted_stores": len(report.stores)})
    if result.standard_delivery and _size(result) > limit:
        result.omitted_plans += _plan_count(result.standard_delivery)
        result.standard_delivery = None
    if result.delivery and _size(result) > limit:
        summary = result.delivery.model_copy(update={"plans": result.delivery.plans[:1]})
        result.omitted_plans += _plan_count(result.delivery) - _plan_count(summary)
        result.delivery = summary
    if _size(result) > limit:
        result.selected = [
            order.model_copy(update={"lines": [], "omitted_lines": len(order.lines)}) for order in result.selected
        ]
    if _size(result) > limit:
        result.selected = [
            order.model_copy(update={"applications": [], "omitted_applications": len(order.applications)})
            for order in result.selected
        ]
    if _size(result) > limit:
        result.omitted_orders = len(result.selected)
        result.selected = []
    if result.delivery and _size(result) > limit:
        result.omitted_plans += _plan_count(result.delivery)
        result.delivery = None
    result.stores = _prefix(result, report.stores, limit)
    result.omitted_stores -= len(result.stores)
    return result


# END_BLOCK_SIZE
