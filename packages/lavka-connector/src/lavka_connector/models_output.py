"""Pydantic output models for the Yandex Lavka MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Yandex Lavka outputs with strict everyday vs first-order/Plus price separation, typed weights and zero PII.
# SCOPE: Typed wire output models only; no personal addresses, coordinates, tokens or I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-LAVKA; M-SOURCES; R-LAVKA-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# LavkaSearchItemOut: One grocery search offer with separate everyday/first-order/Plus prices and unit pricing.
# LavkaSearchResponse: Search response envelope with _meta alias.
# LavkaCardResponse: Product card response with ingredients, nutrition and strict price separation.
# LavkaSelfcheckCheckOut/LavkaSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Yandex Lavka carries the shared validation metadata envelope."""


class LavkaSearchItemOut(BaseModel):
    product_id: str | None = Field(default=None, description="Yandex Lavka internal product identifier.")
    slug: str | None = Field(default=None, description="Canonical URL slug (deepLink) for lavka.yandex.ru/good/<slug>.")
    title: str | None = Field(default=None, description="Product title cleaned of soft hyphens.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday price in rubles; None when out of stock, absent or conditional-only "
            "(never 0, never a first-order or Yandex Plus subscriber price)."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Unconditional strikethrough reference price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional discount percentage when old_price_rub exceeds everyday price_rub; None when OOS or conditional ({MARKETPLACE_PRICE_WORDING}).",
    )
    first_order_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional first-order promo price ('скидка на первый заказ') in rubles when shown; "
            "strictly separate from everyday price_rub — None when absent or out of stock."
        ),
    )
    plus_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Yandex Plus / Ya.Pay / subscription price in rubles when shown separately; "
            "strictly separate from everyday price_rub — None when absent or out of stock."
        ),
    )
    plus_cashback_points: float | None = Field(
        default=None,
        description="Separate Yandex Plus cashback points when shown; never subtracted from price_rub.",
    )
    weight_text: str | None = Field(
        default=None, description="Displayed pack weight/volume/count (e.g. '930 мл', '600 г', '1 кг', '1 шт.')."
    )
    pack_amount: float | None = Field(default=None, description="Parsed numeric pack quantity in pack_unit.")
    pack_unit: str | None = Field(default=None, description="Canonical pack unit: g, kg, ml, l, or pcs.")
    is_weighted: bool = Field(default=False, description="True when the item is sold by variable weight step.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Normalized unit price in rubles per kg/l/piece computed strictly from everyday price_rub; None if unavailable.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Normalized unit denominator: '₽/кг', '₽/л', or '₽/шт'."
    )
    is_available: bool | None = Field(
        default=None, description="True when currently available in the selected Lavka depot, False when out of stock."
    )
    is_low_stock: bool | None = Field(default=None, description="True when Lavka flags low remaining depot stock.")
    max_order_qty: int | None = Field(default=None, description="Maximum orderable units in one basket, if reported.")
    is_adult: bool | None = Field(default=None, description="True for 18+ restricted items.")
    url: str | None = Field(default=None, description="Canonical product URL on lavka.yandex.ru.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL on allowed Yandex image hosts.")


class LavkaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (http_json or cache).")
    count: int = Field(default=0, description="Number of grocery items returned.")
    items: list[LavkaSearchItemOut] = Field(default_factory=list, description="Grocery search offers.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class LavkaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(default=None, description="Yandex Lavka internal product identifier.")
    slug: str | None = Field(default=None, description="Canonical URL slug (deepLink).")
    title: str | None = Field(default=None, description="Product title cleaned of soft hyphens.")
    brand: str | None = Field(default=None, description="Brand name when present on the card.")
    description: str | None = Field(default=None, description="Product description text.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday price in rubles; None when out of stock, absent or conditional-only "
            "(never 0, never a first-order or Yandex Plus subscriber price)."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Unconditional strikethrough reference price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional discount percentage when old_price_rub exceeds everyday price_rub ({MARKETPLACE_PRICE_WORDING}).",
    )
    first_order_price_rub: float | None = Field(
        default=None,
        description="Conditional first-order promo price ('скидка на первый заказ') in rubles, separate from price_rub.",
    )
    plus_price_rub: float | None = Field(
        default=None,
        description="Conditional Yandex Plus / Ya.Pay / subscription price in rubles, separate from price_rub.",
    )
    plus_cashback_points: float | None = Field(
        default=None, description="Separate Yandex Plus cashback points when shown; never subtracted from price_rub."
    )
    weight_text: str | None = Field(default=None, description="Displayed pack weight/volume/count.")
    pack_amount: float | None = Field(default=None, description="Parsed numeric pack quantity in pack_unit.")
    pack_unit: str | None = Field(default=None, description="Canonical pack unit: g, kg, ml, l, or pcs.")
    is_weighted: bool = Field(default=False, description="True when the item is sold by variable weight step.")
    unit_price_rub: float | None = Field(
        default=None, description="Normalized unit price in rubles per kg/l/piece from everyday price_rub."
    )
    unit_price_unit: str | None = Field(default=None, description="Unit denominator: '₽/кг', '₽/л', or '₽/шт'.")
    is_available: bool | None = Field(default=None, description="True when currently available in the selected depot.")
    is_low_stock: bool | None = Field(default=None, description="True when low stock is flagged.")
    max_order_qty: int | None = Field(default=None, description="Maximum orderable units in one basket.")
    is_adult: bool | None = Field(default=None, description="True for 18+ restricted items.")
    ingredients: str | None = Field(default=None, description="Product ingredients / composition when provided.")
    allergens: list[str] = Field(default_factory=list, description="Listed allergen codes/tags when present.")
    calories_per_100g: float | None = Field(default=None, description="Energy value in kcal per 100 g.")
    protein_per_100g: float | None = Field(default=None, description="Protein in g per 100 g.")
    fat_per_100g: float | None = Field(default=None, description="Fat in g per 100 g.")
    carbs_per_100g: float | None = Field(default=None, description="Carbohydrates in g per 100 g.")
    shelf_life: str | None = Field(default=None, description="Shelf life / storage summary when provided.")
    url: str = Field(default="", description="Canonical product URL on lavka.yandex.ru.")
    image_url: str | None = Field(default=None, description="Product image URL on allowed Yandex image hosts.")
    tier_used: str = Field(default="", description="Fetch tier used (http_json or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class LavkaSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class LavkaSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, LavkaSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")
    cache_stats: dict[str, Any] | None = Field(default=None, description="In-memory TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
