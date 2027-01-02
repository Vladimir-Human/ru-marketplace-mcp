"""Pydantic output models for the Yandex Eda Retail (eda.yandex.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Yandex Eda retail grocery outputs with store attribution, weighted produce unit prices and zero PII.
# SCOPE: Typed wire output and private quoted-place evidence; no personal addresses, coordinates, tokens or I/O.
# KEYWORDS: routing fallback, storefront evidence, unconfirmed branch
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-YANDEX-EDA; M-SOURCES; R-YANDEX-EDA-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# YandexEdaSearchItemOut: Keep the card route separate from the store the listing reported.
# YandexEdaSearchResponse: Multi-store retail search response with _meta alias.
# YandexEdaCardResponse: Preserve routed retrieval without treating a missing returned slug as a quoted place.
# YandexEdaSelfcheckCheckOut/YandexEdaSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Yandex Eda Retail carries the shared validation metadata envelope."""


class YandexEdaSearchItemOut(BaseModel):
    product_id: str | None = Field(default=None, description="Yandex Eda product public_id UUID.")
    card_handle: str | None = Field(
        default=None, description="Composite handle '<place_slug>/<product_id>' accepted directly by yandex_eda_card."
    )
    slug: str | None = Field(default=None, description="Product URL slug inside the store catalog.")
    place_slug: str | None = Field(default=None, description="Store route; info:place_unconfirmed means request-only.")
    quoted_place_slug: str | None = Field(default=None, exclude=True, description="Store reported by the listing.")
    store_title: str | None = Field(default=None, description="Retail grocery chain/store display title.")
    brand_slug: str | None = Field(default=None, description="Retail chain brand slug (e.g. 'perekrestok').")
    title: str | None = Field(default=None, description="Product title as listed by the retail store.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday price in rubles (per pack or quantum weight); None when absent, out of stock, "
            "or conditional-only — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Unconditional strikethrough reference price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional discount percentage when old_price_rub exceeds price_rub ({MARKETPLACE_PRICE_WORDING}).",
    )
    plus_price_rub: float | None = Field(
        default=None,
        description="Conditional Yandex Plus / Ya.Pay / subscription price in rubles when shown; separate from price_rub.",
    )
    plus_cashback_points: float | None = Field(
        default=None, description="Separate Yandex Plus cashback points when shown; never subtracted from price_rub."
    )
    weight_text: str | None = Field(
        default=None, description="Displayed pack or quantum weight (e.g. '930 мл', '1.1 кг')."
    )
    pack_amount: float | None = Field(default=None, description="Parsed numeric pack or quantum quantity in pack_unit.")
    pack_unit: str | None = Field(default=None, description="Canonical pack unit: g, kg, ml, l, or pcs.")
    is_weighted: bool = Field(default=False, description="True for weighted produce carrying weight_data.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Normalized unit price in rubles per kg/l/piece (from weight_data or everyday price_rub); None if unavailable.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Normalized unit denominator: '₽/кг', '₽/л', or '₽/шт'."
    )
    is_available: bool | None = Field(default=None, description="True when the item and store are available.")
    in_stock: int | None = Field(default=None, description="Reported remaining store stock count when provided.")
    approval_percent: int | None = Field(
        default=None, description="Buyer approval percentage (0..100, e.g. 92 from '92% (1785)'); None when unrated."
    )
    review_count: int | None = Field(default=None, description="Number of buyer votes behind approval_percent.")
    is_adult: bool | None = Field(default=None, description="True for 18+ restricted items.")
    url: str | None = Field(default=None, description="Canonical product URL on eda.yandex.ru.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL on allowed Yandex image hosts.")


class YandexEdaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    place_slug: str | None = Field(default=None, description="Store slug filter when restricted to one retail store.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (http_json or cache).")
    stores_count: int = Field(default=0, description="Number of distinct retail grocery stores matched.")
    count: int = Field(default=0, description="Number of retail grocery items returned.")
    items: list[YandexEdaSearchItemOut] = Field(default_factory=list, description="Retail grocery search offers.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class YandexEdaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(default=None, description="Yandex Eda product public_id UUID.")
    sku_id: str | None = Field(default=None, description="Cross-store catalog SKU UUID when provided.")
    slug: str | None = Field(default=None, description="Product URL slug inside the store catalog.")
    place_slug: str | None = Field(default=None, description="Store route; info:place_unconfirmed means request-only.")
    quoted_place_slug: str | None = Field(default=None, exclude=True, description="Store reported by the card.")
    store_title: str | None = Field(default=None, description="Retail grocery store display title.")
    brand_slug: str | None = Field(default=None, description="Retail chain brand slug.")
    title: str | None = Field(default=None, description="Product title.")
    brand: str | None = Field(default=None, description="Product manufacturer brand when listed.")
    description: str | None = Field(default=None, description="Product description text.")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles (after unconditional store discount); None when OOS/absent — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Unconditional strikethrough reference price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional discount percentage when old_price_rub exceeds price_rub ({MARKETPLACE_PRICE_WORDING}).",
    )
    plus_price_rub: float | None = Field(
        default=None, description="Conditional Yandex Plus / Ya.Pay price in rubles, strictly separate from price_rub."
    )
    plus_cashback_points: float | None = Field(
        default=None, description="Separate Yandex Plus cashback points when shown; never subtracted from price_rub."
    )
    weight_text: str | None = Field(default=None, description="Displayed pack or quantum weight.")
    pack_amount: float | None = Field(default=None, description="Parsed numeric pack or quantum quantity.")
    pack_unit: str | None = Field(default=None, description="Canonical pack unit: g, kg, ml, l, or pcs.")
    is_weighted: bool = Field(default=False, description="True for weighted produce.")
    unit_price_rub: float | None = Field(
        default=None, description="Normalized unit price in rubles per kg/l/piece from everyday price_rub."
    )
    unit_price_unit: str | None = Field(default=None, description="Unit denominator: '₽/кг', '₽/л', or '₽/шт'.")
    is_available: bool | None = Field(default=None, description="True when available in the selected store.")
    in_stock: int | None = Field(default=None, description="Remaining store stock count when provided.")
    approval_percent: int | None = Field(default=None, description="Buyer approval percentage (0..100).")
    review_count: int | None = Field(default=None, description="Number of buyer votes behind approval_percent.")
    is_adult: bool | None = Field(default=None, description="True for 18+ restricted items.")
    ingredients: str | None = Field(default=None, description="Product composition / ingredients.")
    shelf_life: str | None = Field(default=None, description="Shelf life summary.")
    storage_conditions: str | None = Field(default=None, description="Storage temperature / conditions.")
    manufacturer: str | None = Field(default=None, description="Manufacturer name when listed.")
    categories: list[str] = Field(default_factory=list, description="Store category breadcrumb names.")
    calories_per_100g: float | None = Field(default=None, description="Energy value in kcal per 100 g.")
    protein_per_100g: float | None = Field(default=None, description="Protein in g per 100 g.")
    fat_per_100g: float | None = Field(default=None, description="Fat in g per 100 g.")
    carbs_per_100g: float | None = Field(default=None, description="Carbohydrates in g per 100 g.")
    url: str = Field(default="", description="Canonical product URL on eda.yandex.ru.")
    image_url: str | None = Field(default=None, description="Product image URL on allowed Yandex image hosts.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp_fetch or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class YandexEdaSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class YandexEdaSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, YandexEdaSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")
    cache_stats: dict[str, Any] | None = Field(default=None, description="In-memory TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
