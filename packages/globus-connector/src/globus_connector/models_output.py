"""Pydantic output models for the Globus hypermarket MCP connector.

Globus publishes regular shelf prices alongside «Мой Глобус» loyalty-card
discounts («по карте» / «без карты») and multi-unit bulk tiers («от N шт»),
plus piece items alongside weighted produce (per 1 kg) and deli cuts (per 100 g).
These schemas keep everyday single-unit ``price_rub`` strictly separate from
conditional card and bulk prices, and expose explicit unit/weight/volume fields
so per-100g deli pricing never masquerades as a whole pack or 1 kg price.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Globus grocery search, card, nutrition, spec and selfcheck schemas.
# SCOPE: Grocery price truth (regular vs card vs wholesale), weight/volume/unit fields, no personal data.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-GLOBUS-MODELS; M-GLOBUS; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-COMPARE-CONDITIONAL-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# GlobusSearchItemOut: One Globus grocery search hit with separated regular, card, bulk and unit prices.
# GlobusSearchResponse: Paged Globus search results with store context metadata.
# GlobusSpecOut: One normalized product specification or storage-condition row.
# GlobusNutritionOut: Nutrition facts per 100 g/ml (kcal, protein, fat, carbs) when supplied.
# GlobusCardResponse: Full Globus product card with brand, EAN, specs, nutrition and separated prices.
# GlobusSelfcheckEntry / GlobusSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from typing import Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Globus carries the shared provenance envelope unchanged."""


class GlobusSearchItemOut(BaseModel):
    # Keep the relation between the main price and the tier through local comparison only.
    promotion_scope: Literal["card", "quantity", "card_and_quantity", "unknown"] | None = Field(
        default=None, exclude=True, repr=False
    )
    product_id: str = Field(
        default="",
        description="Compact Globus product id accepted by globus_card (e.g. '713696_ST' or '549855_KG').",
    )
    title: str | None = Field(default=None, description="Product title including pack size or 'вес' marker.")
    ean: str | None = Field(default=None, description="EAN/GTIN barcode digits when published by Globus.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit price in RUB without a loyalty card (for the quoted price_unit: "
            "'1 шт', '1 кг', or '100 г'). Never mixes 'Мой Глобус' card or bulk-tier prices. "
            "Missing or out-of-stock is None, never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional 'Мой Глобус' loyalty-card price in RUB ('по карте'); None when no card promo applies.",
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description="Conditional bulk-tier per-unit price in RUB ('от N шт'); None when no multi-unit tier applies.",
    )
    wholesale_min_qty: int | None = Field(
        default=None,
        description="Minimum unit quantity required for wholesale_price_rub (e.g. 2 or 5); None when absent.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount regular price on unconditional sales — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional sale discount percent — {MARKETPLACE_PRICE_WORDING}.",
    )
    package_type: Literal["piece", "weight"] | None = Field(
        default=None,
        description="'piece' for fixed-pack goods; 'weight' for weighted produce/deli sold by kg or 100 g.",
    )
    price_unit: str | None = Field(
        default=None,
        description="Exact unit price_rub quotes ('1 шт', '1 кг', '100 г'); check before comparing weighted deli items.",
    )
    price_per: str | None = Field(
        default=None,
        description="Upstream display price-per-unit label (may reflect card price when card_price_rub is set).",
    )
    weight_g: int | None = Field(
        default=None,
        description="Pack net weight in grams for piece goods when explicitly stated; None for weighted goods or unknown.",
    )
    volume_ml: int | None = Field(
        default=None,
        description="Pack volume in millilitres for piece liquids when explicitly stated; None when absent.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Everyday regular price normalized per 1 kg or 1 L (derived strictly from price_rub, never card price).",
    )
    unit_price_unit: Literal["кг", "л"] | None = Field(
        default=None,
        description="Denominator unit for unit_price_rub ('кг' or 'л'); None when unit_price_rub is unavailable.",
    )
    min_order_qty: float | None = Field(
        default=None,
        description="Minimum orderable quantity in order_unit (e.g. 0.3 kg for weighted cheese, 1 for piece).",
    )
    order_unit: str | None = Field(
        default=None,
        description="Basket ordering unit ('шт' or 'кг').",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when active and stock_max > 0, False when inactive or zero stock, else None.",
    )
    stock_max: float | None = Field(
        default=None,
        description="Maximum orderable quantity reported by Globus (pieces or kg); None when absent.",
    )
    url: str | None = Field(default=None, description="Canonical https://www.globus.ru/products/... URL.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL when published.")


class GlobusSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Globus.")
    store_id: int | None = Field(
        default=None,
        description="Globus store id returned in SSR context (default 5011 = Moscow/MO online hypermarket).",
    )
    page: int = Field(default=1, description="1-based result page number.")
    total_pages: int | None = Field(default=None, description="Total result pages reported by Globus.")
    sort: str = Field(default="default", description="Sort order applied: default, price_asc, or price_desc.")
    total: int | None = Field(default=None, description="Total matching items reported by Globus.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[GlobusSearchItemOut] = Field(default_factory=list, description="Matching Globus grocery items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class GlobusSpecOut(BaseModel):
    label: str = Field(description="Attribute or storage-condition name.")
    value: str = Field(description="Attribute value as Globus reports it.")


class GlobusNutritionOut(BaseModel):
    energy_kcal: float | None = Field(default=None, description="Energy per 100 g/ml in kcal.")
    protein_g: float | None = Field(default=None, description="Protein per 100 g/ml in grams.")
    fat_g: float | None = Field(default=None, description="Fat per 100 g/ml in grams.")
    carbohydrate_g: float | None = Field(default=None, description="Carbohydrates per 100 g/ml in grams.")


class GlobusCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    promotion_scope: Literal["card", "quantity", "card_and_quantity", "unknown"] | None = Field(
        default=None, exclude=True, repr=False
    )
    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(default="", description="Resolved compact Globus product id (e.g. '713696_ST').")
    store_id: int | None = Field(default=None, description="Globus store id from SSR context (default 5011).")
    title: str | None = Field(default=None, description="Full product title.")
    brand: str | None = Field(default=None, description="Brand name when published.")
    ean: str | None = Field(default=None, description="EAN/GTIN barcode digits when published.")
    vendor_code: str | None = Field(default=None, description="Globus internal vendor/article code.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit price in RUB without a loyalty card (for price_unit). "
            "Never mixes 'Мой Глобус' card or bulk-tier prices. Missing or out-of-stock is None, never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional 'Мой Глобус' loyalty-card price in RUB; None when no card promo applies.",
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description="Conditional bulk-tier per-unit price in RUB ('от N шт'); None when absent.",
    )
    wholesale_min_qty: int | None = Field(
        default=None,
        description="Minimum unit quantity required for wholesale_price_rub; None when absent.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount regular price on unconditional sales — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Unconditional sale discount percent — {MARKETPLACE_PRICE_WORDING}.",
    )
    package_type: Literal["piece", "weight"] | None = Field(
        default=None,
        description="'piece' for fixed packs; 'weight' for weighted goods priced per 1 kg or 100 g.",
    )
    price_unit: str | None = Field(
        default=None,
        description="Exact unit price_rub quotes ('1 шт', '1 кг', '100 г').",
    )
    price_per: str | None = Field(default=None, description="Upstream display price-per-unit text.")
    weight_g: int | None = Field(default=None, description="Pack net weight in grams for piece goods when stated.")
    volume_ml: int | None = Field(default=None, description="Pack volume in millilitres for piece liquids when stated.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Everyday regular price normalized per 1 kg or 1 L (derived strictly from price_rub).",
    )
    unit_price_unit: Literal["кг", "л"] | None = Field(
        default=None,
        description="Denominator unit for unit_price_rub ('кг' or 'л').",
    )
    min_order_qty: float | None = Field(default=None, description="Minimum orderable quantity in order_unit.")
    order_step: float | None = Field(default=None, description="Order quantity step in order_unit.")
    order_unit: str | None = Field(default=None, description="Basket ordering unit ('шт' or 'кг').")
    in_stock: bool | None = Field(
        default=None,
        description="True when active and stock_max > 0, False when inactive or zero stock, else None.",
    )
    stock_max: float | None = Field(default=None, description="Maximum orderable quantity reported by Globus.")
    ingredients: str | None = Field(default=None, description="Ingredients list when supplied.")
    country: str | None = Field(default=None, description="Country of origin when supplied.")
    producer: str | None = Field(default=None, description="Manufacturer name when supplied.")
    shelf_life: str | None = Field(default=None, description="Shelf life statement when supplied.")
    storage_temp: str | None = Field(default=None, description="Storage temperature guidance when supplied.")
    nutrition: GlobusNutritionOut | None = Field(
        default=None, description="Nutrition facts per 100 g/ml when supplied."
    )
    specs: list[GlobusSpecOut] = Field(default_factory=list, description="Structured product attributes.")
    url: str | None = Field(default=None, description="Canonical https://www.globus.ru/products/... URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class GlobusSelfcheckEntry(SelfCheckEntryBase):
    """One Globus selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class GlobusSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Globus connector."""

    connector: str = Field(default="globus", description="Connector name.")
    checks: dict[str, GlobusSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
