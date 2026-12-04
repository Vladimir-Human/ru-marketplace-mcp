"""Pydantic output models for the Azbuka Vkusa (av.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Azbuka Vkusa grocery outputs with nullable prices, separate loyalty prices, and explicit weight units.
# SCOPE: Typed wire output models only; no PII/personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-AV; M-SOURCES; R-AV-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# AvSearchItemOut: One catalog search item with everyday, old, loyalty and per-kg prices cleanly separated.
# AvSearchResponse: Search response envelope with _meta alias.
# AvCardResponse: Product card response envelope with _meta alias.
# AvSelfcheckCheckOut/AvSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Azbuka Vkusa carries the shared envelope unchanged."""


class AvSearchItemOut(BaseModel):
    product_id: str = Field(description="Azbuka Vkusa product code (numeric string preserving leading zeros).")
    title: str | None = Field(default=None, description="Product title as listed on av.ru.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday public price in rubles for the displayed selling unit (package_text); "
            "None when out of stock, hidden, or loyalty-card-only — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Computed everyday percentage discount when old_price_rub > price_rub; None on OOS ({MARKETPLACE_PRICE_WORDING}).",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Vkusomania loyalty-card price in rubles when shown separately; "
            "never substituted for price_rub or unit_price_rub — None when absent."
        ),
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Per-kilogram price in rubles (pricePerWeight) for weighted produce/deli; never a 100 g or pack price.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Reference unit for unit_price_rub ('кг' when present, else None)."
    )
    is_weighted: bool | None = Field(
        default=None, description="True for WEIGHT / PIECE_WEIGHT items sold by weight, False for PIECE items."
    )
    package_text: str | None = Field(
        default=None, description="Displayed selling unit or pack weight (e.g. '200 г', '1 кг', '500 г')."
    )
    weight_g: int | None = Field(default=None, description="Standard selling weight in grams when provided.")
    weight_step_g: int | None = Field(
        default=None, description="Ordering weight step in grams for loose weighted items."
    )
    is_available: bool | None = Field(
        default=None, description="True when inStock with positive stock, False when outOfStock/unpurchasable."
    )
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale; None when unrated."
    )
    review_count: int | None = Field(
        default=None, description="Count of customer reviews reported in reviewSummary; None when absent."
    )
    labels: list[str] = Field(default_factory=list, description="Catalog badge labels (e.g. 'фермерский продукт').")
    url: str | None = Field(default=None, description="Canonical product URL on https://av.ru/i/<code>/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on images.av.ru.")


class AvSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    page: int = Field(default=1, description="1-based page number requested.")
    sort: str = Field(default="popular", description="Sort order applied.")
    total_results: int | None = Field(default=None, description="Total matching products reported by av.ru.")
    total_pages: int | None = Field(default=None, description="Total result pages reported by av.ru.")
    tier_used: str = Field(default="cdp", description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned on this page.")
    items: list[AvSearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class AvCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(description="Azbuka Vkusa product code (preserving leading zeros).")
    title: str | None = Field(default=None, description="Product title from the card.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday public price in rubles for package_text; None when out of stock, hidden, "
            "or loyalty-card-only — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Computed everyday percentage discount when old_price_rub > price_rub; None on OOS ({MARKETPLACE_PRICE_WORDING}).",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Vkusomania loyalty-card price in rubles when shown separately; "
            "never substituted for price_rub or unit_price_rub — None when absent."
        ),
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Per-kilogram price in rubles (pricePerWeight) for weighted produce/deli; never a 100 g or pack price.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Reference unit for unit_price_rub ('кг' when present, else None)."
    )
    is_weighted: bool | None = Field(
        default=None, description="True for WEIGHT / PIECE_WEIGHT items sold by weight, False for PIECE items."
    )
    package_text: str | None = Field(
        default=None, description="Displayed selling unit or pack weight (e.g. '200 г', '1 кг', '125 г')."
    )
    weight_g: int | None = Field(default=None, description="Standard selling weight in grams when provided.")
    weight_step_g: int | None = Field(
        default=None, description="Ordering weight step in grams for loose weighted items."
    )
    is_available: bool | None = Field(
        default=None, description="True when inStock and purchasable, False when outOfStock/unpurchasable."
    )
    stock_level: int | None = Field(default=None, description="Reported numeric stock level; None when absent.")
    brand: str | None = Field(default=None, description="Brand display name from brandData.")
    country: str | None = Field(default=None, description="Origin country name from countryData.")
    manufacturer: str | None = Field(default=None, description="Manufacturer name from manufacturerData.")
    categories: list[str] = Field(default_factory=list, description="Category hierarchy breadcrumb titles.")
    description: str | None = Field(default=None, description="Product description text (untrusted catalog prose).")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale from reviewSummary; None when unrated."
    )
    review_count: int | None = Field(
        default=None, description="Total number of reviews from reviewSummary; review authors are never exposed."
    )
    labels: list[str] = Field(default_factory=list, description="Catalog badge labels.")
    url: str = Field(default="", description="Canonical product URL on https://av.ru/i/<code>/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on images.av.ru.")
    tier_used: str = Field(default="cdp", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class AvSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class AvSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, AvSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
