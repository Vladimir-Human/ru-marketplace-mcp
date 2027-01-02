"""Request-local price and checkout policies. Validate private inputs before any source call.

START_MODULE_CONTRACT
PURPOSE: Share optional eligibility, freshness and location settings without changing the standard price.
SCOPE: One request and its child tasks. Never record a profile, personal coordinates or payment details.
DEPENDS: checkout_context, freshness, grocery_location, offer_flow, models_output and mcp_core.errors.
LINKS: M-COMPARE-SHOPPING; R-COMPARE-CHECKOUT; R-OFFER-FRESHNESS; R-GROCERY-LOCATION; R-COMPARE-BASKET.interruption; R-COMPARE-BASKET.freshness.
KEYWORDS: gated card, search coverage, checkout scope.
END_MODULE_CONTRACT
START_MODULE_MAP
  scenario: Validate once and release all context on cancellation, validation failure or return.
  priced: Pass the source gate and basket shortlist to verification before fitting; record once and recheck age.
  _display: Fit the report and any personalized pricing from the same current set of receipts.
  retain_terms: Preserve structured quote roles before adapters discard native item details.
END_MODULE_MAP
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any

from mcp_core.errors import BadRequestError, raise_tool_error
from pydantic import BaseModel, ConfigDict, Field

from compare_connector.checkout_context import CheckoutRequest, parse_checkout
from compare_connector.deal_adapters import observe_native
from compare_connector.decide import _fit_answer
from compare_connector.freshness import CardGate, FreshnessPolicy, VerifyOffer, observe_card_terms
from compare_connector.grocery_location import card_check_location, grocery_location, located_card
from compare_connector.grocery_pricing import native_promotions, native_scope
from compare_connector.models_output import CompareResponse, MarketOffer
from compare_connector.offer_flow import CardShortlist, at_publication, observed_source, qualify
from compare_connector.unit_price import SortBy

__all__ = [
    "CardShortlist",
    "Options",
    "card_check_location",
    "current",
    "located_card",
    "observe_card_terms",
    "observed_source",
    "priced",
    "retain_terms",
    "scenario",
]
Options = Annotated[dict[str, Any] | None, Field(description="Optional location, freshness and checkout; see guide.")]


class ComparisonOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    location: str | dict[str, Any] | None = Field(default=None, repr=False)
    freshness: FreshnessPolicy | None = None
    checkout: CheckoutRequest | None = Field(default=None, repr=False)


_current: ContextVar[ComparisonOptions | None] = ContextVar("comparison_options", default=None)


def current() -> ComparisonOptions:
    return _current.get() or ComparisonOptions()


@contextmanager
def scenario(
    options: dict[str, Any] | None, *, basket: bool = False, sort_by: SortBy = "price"
) -> Iterator[ComparisonOptions]:
    try:
        request = ComparisonOptions.model_validate({} if options is None else options)
        parse_checkout(request.checkout, basket=basket, sort_by=sort_by)
    except ValueError:
        raise_tool_error(
            BadRequestError("invalid options: check location, freshness, checkout and sort_by=price for checkout")
        )
    with grocery_location(request.location):
        token = _current.set(request)
        try:
            yield request
        finally:
            _current.reset(token)


async def priced(
    response: CompareResponse,
    verify: VerifyOffer,
    timeout: float,
    stock: bool,
    order: SortBy,
    fit: bool,
    record: Callable[[CompareResponse], None],
    *,
    card_gate: CardGate | None = None,
    cards: CardShortlist | None = None,
) -> CompareResponse:
    settings = current()
    response = await qualify(
        response,
        policy=settings.freshness,
        verify_offer=verify,
        in_stock_only=stock,
        timeout_s=timeout,
        sort_by=order,
        card_gate=card_gate,
        card_shortlist=cards,
    )
    preview = _display(response, settings, stock, fit)
    # Keep the historical sample (including its size cut), but never rank only those clipped rows.
    record(preview)
    if settings.freshness is not None:
        final = at_publication(response, settings.freshness, stock, order)
        if final is not response:
            return _display(final, settings, stock, fit)
    return preview


def _display(response: CompareResponse, settings: ComparisonOptions, stock: bool, fit: bool) -> CompareResponse:
    if not fit:
        return response  # basket needs every candidate, not a truncated or per-item report
    if settings.checkout is not None and settings.checkout.profile is not None:
        from compare_connector.checkout import personalized_shelf

        response.personalized = personalized_shelf(
            response, profile=settings.checkout.profile, in_stock_only=stock, freshness=settings.freshness
        )
    return _fit_answer(response)


def retain_terms(offer: MarketOffer, native: Any) -> None:
    """Only native typed amounts and evidence for this exact listing. Never parse a prose warning."""
    observe_native(offer, native)
    settings = _current.get()
    if settings is None or settings.checkout is None or settings.checkout.profile is None:
        return
    offer.promotions = native_promotions(
        offer,
        card_price_rub=getattr(native, "card_price_rub", None),
        promo_condition=getattr(native, "promo_condition", None),
        promotion_scope=native_scope(offer.source, native),
        wholesale_price_rub=getattr(native, "wholesale_price_rub", None),
        wholesale_min_qty=getattr(native, "wholesale_min_qty", None),
        first_order_price_rub=getattr(native, "first_order_price_rub", None),
    )
