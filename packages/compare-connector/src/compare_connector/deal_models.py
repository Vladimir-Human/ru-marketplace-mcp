"""Request, normalized evidence and bounded response for grocery promotion discovery.

START_MODULE_CONTRACT
PURPOSE: Keep the shelf price, crossed reference, conditional quote and verified price reduction distinct.
SCOPE: No I/O or buyer identifiers. The shopper fields are opt-in facts, not credentials.
DEPENDS: Pydantic; mcp_core.grocery_location, sources, source_selection, price_history;
         compare_connector.freshness, models_output, promotion_rules.
LINKS: M-COMPARE-DEAL-MODELS; M-COMPARE-DEALS; R-COMPARE-GROCERY-DEALS; R-INPUT-TRUST; R-NO-FABRICATION.
       R-GROCERY-LOCATION.input; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification.
END_MODULE_CONTRACT
START_MODULE_MAP
  DealRequest: Strict bounded search filters and grocery source vocabulary.
  DealTerms / DealCandidate: Independent price conditions and the actual offer they qualify.
  Promotion / DealResult: Price roles, evidence, applicability, page and coverage diagnostics.
END_MODULE_MAP
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from mcp_core.grocery_location import LocationEvidence, normalize_location
from mcp_core.price_history import PriceHistoryAnalysis
from mcp_core.source_selection import canonical
from mcp_core.sources import CATEGORY_PRESETS, MOUNTABLE
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from compare_connector.freshness import FreshnessPolicy
from compare_connector.models_output import MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.promotion_rules import OfferPromotion

GROCERY = CATEGORY_PRESETS["grocery"]
SortBy = Literal["relevance", "price", "unit_price", "savings", "verified_discount"]
PromotionType = Literal[
    "direct_discount",
    "loyalty_price",
    "first_order",
    "multi_buy",
    "bundle",
    "mix_and_match",
    "basket_threshold",
    "coupon",
    "subscription",
    "clearance",
    "unknown",
]
Eligibility = Literal["eligible", "not_eligible", "unknown"]
PriceRole = Literal["ordinary", "conditional", "unknown"]
Amount = Annotated[float, Field(gt=0, le=1e12)]


# START_BLOCK_REQUEST
def _text(value: object) -> str:
    if not isinstance(value, str) or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in value):
        raise ValueError("expected plain text without control characters")
    if not any(ch.isalnum() for ch in value):
        raise ValueError("expected at least one letter or number")
    return " ".join(value.split())


Label = Annotated[str, Field(min_length=1, max_length=80), BeforeValidator(_text)]
Filter = Annotated[str, Field(min_length=2, max_length=80), BeforeValidator(_text)]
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


class DealProfile(BaseModel):
    """Explicit buyer facts only. An omitted program or source does not prove eligibility."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    loyalty_programs: list[LoyaltyProgram] | None = Field(default=None, max_length=32)
    subscriptions: list[Subscription] | None = Field(default=None, max_length=32)
    payment_methods: list[PaymentMethod] | None = Field(default=None, max_length=32)
    first_order_eligible: dict[str, bool] = Field(default_factory=dict)
    existing_customer: dict[str, bool] = Field(default_factory=dict)

    @field_validator("first_order_eligible", "existing_customer")
    @classmethod
    def _canonical_keys(cls, values: dict[str, bool]) -> dict[str, bool]:
        if any(key not in MOUNTABLE for key in values):
            raise ValueError("buyer flags require canonical marketplace names")
        return values


class DealRequest(BaseModel):
    """All amounts are RUB. Omit the query for a bounded topic sample, not a full catalog."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)

    query: Annotated[str, Field(min_length=2, max_length=200), BeforeValidator(_text)] | None = None
    category: Filter | None = Field(default=None, description="One to three comma-separated grocery categories.")
    brand: Filter | None = None
    sources: list[Label] = Field(
        default_factory=lambda: ["@grocery"],
        min_length=1,
        max_length=32,
        description="Enabled grocery stores or aliases; defaults to @grocery.",
    )
    min_discount_pct: float | None = Field(default=None, ge=0, le=100, description="Posted, not verified, percentage.")
    max_price_rub: Amount | None = Field(default=None, description="Pack price, never a per-weight rate.")
    max_unit_price_rub: Amount | None = Field(default=None, description="RUB per stated kg, litre or piece.")
    sort_by: SortBy = Field(
        default="relevance", description="savings uses posted differences, not verified reductions."
    )
    in_stock_only: bool = False
    include_conditional: bool = Field(default=False, description="Show restricted quotes as separate alternatives.")
    loyalty_profile: DealProfile | None = Field(default=None, repr=False, description="Opt-in eligibility facts only.")
    location: str | dict[str, Any] | None = Field(default=None, repr=False, exclude=True)
    freshness: FreshnessPolicy | None = Field(default=None, description="Optional age limit and bounded card checks.")
    new_since_days: int | None = Field(default=None, ge=1, le=365, description="Requires a published promotion start.")
    limit: int = Field(default=10, ge=1, le=50, description="Maximum combined promotions and alternatives per page.")
    cursor: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,5}$", description="Offset in the ranked sample.")

    @field_validator("location")
    @classmethod
    def _target(cls, value: str | dict[str, Any] | None) -> str | dict[str, Any] | None:
        normalize_location(value)
        return value

    @field_validator("sources")
    @classmethod
    def _grocery_only(cls, sources: list[str]) -> list[str]:
        if any(s.lower() != "@grocery" and canonical(s) not in GROCERY for s in sources):
            raise ValueError("sources must be grocery stores or @grocery")
        return sources

    @field_validator("category")
    @classmethod
    def _bounded_categories(cls, category: str | None) -> str | None:
        if category is not None:
            parts = _categories(category)
            if len(parts) > 3 or any(len(_text(c)) < 2 for c in parts):
                raise ValueError("expected one to three grocery categories")
        return category

    @property
    def categories(self) -> list[str]:
        return _categories(self.category) if self.category else []


def _categories(category: str) -> list[str]:
    # Do not split the decimal comma in e.g. «молоко 3,2%».
    return [part.strip() for part in re.split(r"(?<![0-9]),|,(?![0-9])", category)]


# END_BLOCK_REQUEST


# START_BLOCK_DEAL_EVIDENCE
class DealTerms(BaseModel):
    """One independent promotion. Unknown stacking rules or conditions are never permission."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)

    promotion_type: PromotionType = "unknown"
    campaign_name: str | None = None
    conditions: str | None = None
    old_price_rub: Amount | None = Field(default=None, description="Seller reference, not an observed former price.")
    conditional_price_rub: Amount | None = None
    advertised_discount_pct: float | None = Field(default=None, gt=0, le=100)
    min_quantity: Amount | None = None
    quantity_unit: Literal["pcs", "kg"] | None = None
    max_quantity: Amount | None = None
    min_basket_rub: Amount | None = None
    loyalty_program: str | None = None
    subscription: str | None = None
    payment_method: str | None = None
    requires_coupon: bool | None = None
    required_store_key: str | None = None
    required_region: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    stackable: bool | None = None


@dataclass(frozen=True, slots=True)
class DealCandidate:
    """One observation. Any supplied analysis must concern this SKU, store and region only."""

    offer: MarketOffer
    observed_at: str = ""
    region: str = ""
    terms: tuple[DealTerms, ...] = ()
    history: PriceHistoryAnalysis | None = None
    fresh: bool | None = None
    quote_unit: str = ""
    gtin: str = ""
    category: str = ""
    location: LocationEvidence | None = None  # Internal native checkout proof, never a requested address.
    bound_promotions: tuple[OfferPromotion, ...] = ()  # Native roles, kept only for a matching card recheck.
    promo_denial: Literal["confirmed", "conflicting"] | None = None  # Never inferred from empty terms.

    @property
    def old_price_rub(self) -> float | None:
        return next((t.old_price_rub for t in self.terms if t.promotion_type in {"direct_discount", "clearance"}), None)


# END_BLOCK_DEAL_EVIDENCE


# START_BLOCK_OUTPUT
class Promotion(DealTerms):
    """One quote with its own conditions, never a sum of campaigns or a delivery promise."""

    source: str
    store_key: str | None
    region: str | None
    product_id: str
    variant_id: str | None
    gtin: str | None
    title: str
    brand: str | None
    category: str | None
    url: str | None
    in_stock: bool | None
    observed_at: str | None
    fresh: bool | None
    freshness: OfferFreshness | None = Field(
        default=None, description="Price, stock and verification evidence for this listing."
    )
    search_freshness: OfferFreshness | None = Field(
        default=None, description="Original search receipt, retained separately on card checks."
    )
    promotion_verified: bool = Field(
        default=False,
        description="Card re-confirmed these exact terms, not historical savings or personal entitlement.",
    )
    eligibility: Eligibility
    price_role: PriceRole
    sale_basis: Literal["pack", "weight_step", "weighed_pack"]
    quote_unit: str | None
    package_quantity: float | None
    unit_price_unit: Literal["kg", "l", "pcs"] | None
    regular_price_rub: float | None = Field(description="Current unconditional quote, including an open sale.")
    promotion_price_rub: float | None = Field(description="Current quote only when publicly advertised on sale.")
    unknown_price_rub: float | None
    regular_unit_price_rub: float | None
    promotion_unit_price_rub: float | None
    conditional_unit_price_rub: float | None
    discount_basis: Literal["native", "price_pair"] | None
    advertised_savings_rub: float | None = Field(description="Positive difference between posted prices, not history.")
    history_status: Literal["unknown", "not_confirmed", "verified"]
    history_count: int | None
    history_median_rub: float | None
    historically_verified_discount_pct: float | None
    historically_verified_savings_rub: float | None
    cross_store_price_advantage_rub: float | None
    comparison_source: str | None
    comparison_store_key: str | None
    savings_unknown: bool
    reasons: list[str]


class DealResult(BaseModel):
    """Page of a bounded sample. Even all sources answering is not exhaustive coverage."""

    promotions: list[Promotion] = Field(description="Public markdowns or evidence-backed ordinary-price advantages.")
    alternatives: list[Promotion] = Field(description="Unverified matches and opt-in restricted quotes; check reasons.")
    filters: dict[str, str | list[str] | bool | int | float]
    complete: Literal[False] = False
    sources_queried: list[str]
    sources_failed: list[str]
    source_outcomes: list[SourceOutcome]
    search_sources: list[str]
    catalog_sources: list[str] = Field(default_factory=list)
    topics: list[str]
    per_topic_limit: int | None
    observed_at: str | None
    offers_considered: int = Field(description="Rows inspected, before filtering and deduplication.")
    total_matches: int = Field(description="Distinct sampled quotes including alternatives, before paging.")
    next_cursor: str | None
    warnings: list[str]


# END_BLOCK_OUTPUT
