"""Explicit checkout scenarios. No rates, memberships or pickup availability inferred from a chain name.

START_MODULE_CONTRACT
PURPOSE: Validate branch tariffs and user limits before any comparison requests.
SCOPE: Strict, bounded input; a supplied quote is a caller declaration, not a live verification.
DEPENDS: Pydantic; typing.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.delivery; R-NO-FABRICATION; R-SCHEMA-LIMITS.
END_MODULE_CONTRACT
START_MODULE_MAP
  DeliveryRate: One independent tariff for one source, storefront, method, slot and membership.
  DeliveryOptions: Exact scenario selectors, total extra-charge cap and unique rate scopes.
END_MODULE_MAP
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


# START_BLOCK_DELIVERY_INPUT
def _whole_kopecks(value: float) -> float:
    # A tolerance on a float multiple must not turn a positive sub-kopeck fee into zero.
    if round(value, 2) != value:
        raise ValueError("amount must be in whole kopecks")
    return value


_Amount = Annotated[
    float, Field(ge=0, le=1_000_000_000, multiple_of=0.01, allow_inf_nan=False), AfterValidator(_whole_kopecks)
]
_Key = Annotated[str, Field(max_length=96, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
_Slot = Annotated[str, Field(max_length=48, pattern=r"^[0-9A-Za-zА-Яа-яЁё][0-9A-Za-zА-Яа-яЁё_:.+ /-]*$")]
Method = Literal["delivery", "pickup"]
Provenance = Literal["manual", "estimate", "confirmed"]


class DeliveryRate(BaseModel):
    """One full tariff. Omitted add-ons mean none; specify null for an unknown mandatory fee."""

    model_config = ConfigDict(strict=True, extra="forbid")

    source: str = Field(max_length=48, pattern=r"^[a-z][a-z0-9_]*$", description="Canonical source name.")
    store_key: _Key = Field(description="Exact native storefront id within this source.")
    fee_rub: _Amount | None = Field(
        default=None, description="Delivery or pickup charge; zero only if explicitly free."
    )
    provenance: Provenance = Field(default="manual", description="Caller-declared origin, not verified by this tool.")
    method: Method = "delivery"
    time_slot: _Slot | None = None
    subscription: _Key | None = Field(default=None, description="Require this membership for this tariff only.")
    min_order_rub: _Amount = Field(default=0, description="Minimum goods subtotal after eligible promotions.")
    free_from_rub: _Amount | None = Field(default=None, description="Waive only fee_rub at or above this subtotal.")
    service_fee_rub: _Amount | None = 0
    other_fee_rub: _Amount | None = Field(default=0, description="Other mandatory charges for this order.")
    small_order_below_rub: _Amount | None = None
    small_order_fee_rub: _Amount | None = Field(
        default=None, description="Surcharge strictly below small_order_below_rub."
    )

    @model_validator(mode="after")
    def _paired_surcharge(self) -> Self:
        if (self.small_order_below_rub is None) != (self.small_order_fee_rub is None):
            raise ValueError("small_order_below_rub and small_order_fee_rub must be specified together")
        return self


class DeliveryOptions(BaseModel):
    """Opt in to checkout estimates using only the supplied branch-specific tariffs."""

    model_config = ConfigDict(strict=True, extra="forbid")

    max_stores: int = Field(default=3, ge=1, le=3, description="Maximum separate storefront orders.")
    max_extra_rub: _Amount | None = Field(default=None, description="Cap all fees across the order, not each branch.")
    method: Literal["delivery", "pickup", "either"] = "delivery"
    time_slot: _Slot | None = Field(
        default=None, description="Match this exact slot, or only unslotted rates if absent."
    )
    subscriptions: list[_Key] = Field(
        default_factory=list, max_length=8, description="Explicitly available memberships."
    )
    rates: list[DeliveryRate] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def _unique_rates(self) -> Self:
        scopes = {(r.source, r.store_key, r.method, r.time_slot, r.subscription) for r in self.rates}
        if len(scopes) != len(self.rates):
            raise ValueError("duplicate tariff for the same source, storefront, method, slot and membership")
        return self


# END_BLOCK_DELIVERY_INPUT
