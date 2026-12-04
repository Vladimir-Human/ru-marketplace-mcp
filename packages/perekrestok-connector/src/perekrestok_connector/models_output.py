"""Pydantic output models for the Perekrestok (perekrestok.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Perekrestok grocery outputs with nullable kopeck-converted prices, separate conditional prices and explicit units.
# SCOPE: Typed wire output models only; no PII/personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-PEREKRESTOK; M-SOURCES; R-PEREKRESTOK-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# PerekrestokSearchItemOut: One catalog feed item with everyday/old/conditional price and weight/unit separation.
# PerekrestokSearchResponse: Paginated search response envelope with _meta alias.
# PerekrestokCardResponse: Product card response envelope with _meta alias.
# PerekrestokSelfcheckCheckOut/PerekrestokSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Perekrestok carries the shared validation envelope unchanged."""


class PerekrestokSearchItemOut(BaseModel):
    product_id: str | None = Field(default=None, description="Perekrestok positive numeric PLU code.")
    title: str | None = Field(default=None, description="Product title from the catalog.")
    price_rub: float | None = Field(
        default=None,
        description="Everyday single-unit price in rubles; None when absent, OOS, or conditional-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough regular price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Х5 Клуб / loyalty or multi-buy promo price in rubles when shown separately; "
            "never substituted for price_rub — None when absent or OOS."
        ),
    )
    promo_condition: str | None = Field(
        default=None,
        description="Condition required for card_price_rub (e.g. 'от 2 шт', 'Х5 Клуб').",
    )
    unit: str | None = Field(default=None, description="Pricing unit ('шт', 'кг', '100 г').")
    is_weighted: bool = Field(default=False, description="True when priced by weight (e.g. per kg).")
    weight_g: int | None = Field(
        default=None, description="Explicit package net weight in grams; None for loose weighted items."
    )
    volume_ml: int | None = Field(
        default=None, description="Explicit package volume in milliliters; None when undeclared."
    )
    package_text: str | None = Field(default=None, description="Explicit unit/step or pack size label.")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on 0..5 scale (from 0..500); None when unrated."
    )
    rating_count: int | None = Field(default=None, description="Total number of star ratings; None when absent.")
    review_count: int | None = Field(default=None, description="Number of written reviews; None when absent.")
    is_available: bool | None = Field(
        default=None, description="True when in stock, False when out of stock, else None."
    )
    url: str | None = Field(default=None, description="Canonical product URL on www.perekrestok.ru.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL on tsx.x5static.net.")


class PerekrestokSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    page: int = Field(default=1, description="1-based page number.")
    has_next_page: bool = Field(default=False, description="Whether upstream reports another page of matches.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned.")
    items: list[PerekrestokSearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PerekrestokCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(default=None, description="Perekrestok positive numeric PLU code.")
    title: str | None = Field(default=None, description="Product title from the card.")
    brand: str | None = Field(default=None, description="Product brand when published on the card.")
    price_rub: float | None = Field(
        default=None,
        description="Everyday single-unit price in rubles; None when absent, OOS, or conditional-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough regular price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Х5 Клуб / loyalty or multi-buy promo price in rubles when shown separately; "
            "never substituted for price_rub — None when absent or OOS."
        ),
    )
    promo_condition: str | None = Field(
        default=None,
        description="Condition required for card_price_rub (e.g. 'от 2 шт', 'Х5 Клуб').",
    )
    unit: str | None = Field(default=None, description="Pricing unit ('шт', 'кг', '100 г').")
    is_weighted: bool = Field(default=False, description="True when priced by weight (e.g. per kg).")
    weight_g: int | None = Field(
        default=None, description="Explicit package net weight in grams; None for loose weighted items."
    )
    volume_ml: int | None = Field(
        default=None, description="Explicit package volume in milliliters; None when undeclared."
    )
    package_text: str | None = Field(default=None, description="Explicit unit/step or pack size label.")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on 0..5 scale (from 0..500); None when unrated."
    )
    rating_count: int | None = Field(default=None, description="Total number of star ratings; None when absent.")
    review_count: int | None = Field(default=None, description="Number of written reviews; None when absent.")
    is_available: bool | None = Field(
        default=None, description="True when in stock, False when out of stock, else None."
    )
    category: str | None = Field(default=None, description="Primary category title.")
    description: str | None = Field(default=None, description="Product description text when published.")
    features: dict[str, str] = Field(default_factory=dict, description="Key nutrition and storage characteristics.")
    url: str = Field(default="", description="Canonical product URL on www.perekrestok.ru.")
    image_url: str | None = Field(default=None, description="Product image URL on tsx.x5static.net.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PerekrestokSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class PerekrestokSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, PerekrestokSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
