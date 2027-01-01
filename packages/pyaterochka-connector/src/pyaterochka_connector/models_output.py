"""Pydantic output models for the Pyaterochka (5ka.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Pyaterochka grocery outputs with nullable prices, separate X5 Club/promo prices and explicit units.
# SCOPE: Typed wire output models only; no PII/personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-PYATEROCHKA; M-SOURCES; R-PYATEROCHKA-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# PyaterochkaSearchItemOut: One catalog search item with regular/old/conditional price and weight/unit separation.
# PyaterochkaSearchResponse: Search response envelope with _meta alias.
# PyaterochkaCardResponse: Product card response envelope with _meta alias.
# PyaterochkaSelfcheckCheckOut/PyaterochkaSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Pyaterochka carries the shared validation envelope unchanged."""


class PyaterochkaSearchItemOut(BaseModel):
    product_id: str | None = Field(default=None, description="Pyaterochka positive numeric PLU code.")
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
        description="Condition required for card_price_rub (e.g. 'от 3 шт', 'Х5 Клуб', 'от суммы корзины').",
    )
    unit: str | None = Field(default=None, description="Pricing unit ('шт', 'кг', '100 г').")
    is_weighted: bool = Field(default=False, description="True when priced by weight (per kg or per 100 g).")
    weight_g: int | None = Field(
        default=None, description="Explicit package net weight in grams; None when undeclared."
    )
    volume_ml: int | None = Field(
        default=None, description="Explicit package volume in milliliters; None when undeclared."
    )
    package_text: str | None = Field(
        default=None, description="Catalog unit or package label (e.g. '1.4 л', 'Цена за 100 г')."
    )
    rating: float | None = Field(default=None, description="Aggregate star rating on 0..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Count of star ratings (rates_count); None when absent.")
    is_available: bool | None = Field(
        default=None, description="True when in stock, False when out of stock, else None."
    )
    url: str | None = Field(default=None, description="Canonical product URL on 5ka.ru.")
    image_url: str | None = Field(default=None, description="Product image URL on catalog-images.x5static.net.")


class PyaterochkaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (cdp, snapshot or cache).")
    count: int = Field(default=0, description="Number of items returned.")
    items: list[PyaterochkaSearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PyaterochkaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(default=None, description="Pyaterochka positive numeric PLU code.")
    title: str | None = Field(default=None, description="Product title from the card.")
    brand: str | None = Field(default=None, description="Product brand attribute when reported.")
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
        description="Condition required for card_price_rub (e.g. 'от 3 шт', 'Х5 Клуб').",
    )
    unit: str | None = Field(default=None, description="Pricing unit ('шт', 'кг', '100 г').")
    is_weighted: bool = Field(default=False, description="True when priced by weight (per kg or per 100 g).")
    weight_g: int | None = Field(
        default=None, description="Explicit package net weight in grams; None when undeclared."
    )
    volume_ml: int | None = Field(
        default=None, description="Explicit package volume in milliliters; None when undeclared."
    )
    package_text: str | None = Field(default=None, description="Catalog unit or package label.")
    rating: float | None = Field(default=None, description="Aggregate star rating on 0..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Count of star ratings (rates_count); None when absent.")
    is_available: bool | None = Field(
        default=None, description="True when in stock, False when out of stock, else None."
    )
    category: str | None = Field(default=None, description="Leaf category name from navigation_section.")
    ingredients: str | None = Field(default=None, description="Ingredients text when published on the card.")
    nutrients: dict[str, str] = Field(
        default_factory=dict, description="Nutrition facts per 100 g (proteins, fats, carbs, kcal)."
    )
    url: str = Field(default="", description="Canonical product URL on 5ka.ru.")
    image_url: str | None = Field(default=None, description="Product image URL on catalog-images.x5static.net.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp, snapshot or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PyaterochkaSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class PyaterochkaSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, PyaterochkaSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
