"""Typed output models for the VkusVill (vkusvill.ru) grocery connector.

Prices keep four roles strictly separate:
  - ``price_rub``: everyday single-unit price (per ``price_unit``) in roubles; None when absent, never 0.
  - ``wholesale_price_rub``: conditional multi-buy price (e.g. «При покупке от 2 шт»), never promoted to ``price_rub``.
  - ``card_price_rub``: conditional loyalty-card / «Любимый продукт» / «Зелёный ценник» price when shown, never promoted.
  - ``old_price_rub``: struck-through reference price on unconditional sales, qualified with ``MARKETPLACE_PRICE_WORDING``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for VkusVill.
# SCOPE: Public Pydantic output schemas with strict grocery price-role separation, weight/unit fields, and zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-VKUSVILL; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# VkusvillProduct: One search listing row with everyday, bulk, card, old prices and explicit weight/unit fields.
# VkusvillSearchResponse: Paginated search response with match totals and validation metadata.
# VkusvillCardResponse: Full grocery product card with prices, weight/unit, nutrition (KBJU), and composition.
# VkusvillSelfcheckEntry/VkusvillSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for VkusVill pages."""

    extraction: str = Field(
        default="",
        description="How the answer was obtained: 'search_html' (/search/?q=...) or 'card_html' (/goods/<slug>/).",
    )


class VkusvillProduct(BaseModel):
    """One VkusVill grocery search listing row."""

    product_id: str = Field(default="", description="Numeric VkusVill catalog ID (data-xmlid / trailing slug digits).")
    slug: str = Field(default="", description="URL slug under /goods/<slug>/ — pass to vkusvill_card for full detail.")
    title: str = Field(default="", description="Product title as displayed by VkusVill.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday single-unit retail price in roubles (per price_unit, e.g. /шт or /кг). "
            "None when absent, unparseable, or out of stock (in_stock=False) — never 0. "
            "Never carries wholesale_price_rub or card_price_rub."
        ),
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional multi-buy / bulk-tier price in roubles (VkusVill orange tag «При покупке от N шт/кг»). "
            "Not a single-unit everyday price."
        ),
    )
    wholesale_condition: str = Field(
        default="",
        description="Displayed multi-buy threshold notice for wholesale_price_rub (e.g. 'При покупке от 2 шт по 06.12').",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional loyalty-card / «Любимый продукт» / «Зелёный ценник» price in roubles when shown. "
            "Not an everyday price."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price on unconditional sales in roubles, {MARKETPLACE_PRICE_WORDING}. Never quote as the price.",
    )
    price_unit: str = Field(
        default="",
        description="Pricing unit attached to price_rub on the tag (e.g. 'шт', 'кг', '100 г', 'уп').",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Normalized price per unit_price_unit ('кг' or 'л') in roubles: directly from VkusVill when quoted per kg/100g, "
            "or derived from everyday price_rub and package weight_g/volume_ml. None if unavailable."
        ),
    )
    unit_price_unit: str = Field(
        default="",
        description="Unit for unit_price_rub ('кг' or 'л'), empty when unit_price_rub is None.",
    )
    weight_text: str = Field(
        default="",
        description="Displayed package weight/volume string (e.g. '1 л', '150 г', '~100 г', '1 уп').",
    )
    weight_g: float | None = Field(
        default=None,
        description="Package mass in grams when upstream specifies grams/kilograms; None for volume-only or loose goods.",
    )
    volume_ml: float | None = Field(
        default=None,
        description="Package volume in millilitres when upstream specifies ml/litres; None for mass-only goods.",
    )
    is_weighted: bool = Field(
        default=False,
        description="True for loose per-kg/per-100g items or variable-weight pre-cut pieces priced by weight.",
    )
    promo_notice: str = Field(
        default="",
        description="Displayed price/promo badge note (e.g. 'Исчезающий вид', 'Новинка', 'При покупке от 2 шт по 06.12').",
    )
    labels: list[str] = Field(
        default_factory=list,
        description="Product tag badges shown on the tile (e.g. 'Супермаркет', 'Без лактозы', 'На развес').",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when add-to-cart is active, False when marked out of stock, None if unknown.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when shown.")
    url: str = Field(default="", description="Canonical product page URL on https://vkusvill.ru.")
    image: str = Field(default="", description="Primary product thumbnail URL on img.vkusvill.ru.")


class VkusvillSearchResponse(BaseModel):
    """Paginated search result from VkusVill."""

    query: str = Field(default="", description="Search query as sent to VkusVill.")
    page: int = Field(default=1, description="1-based page number (PAGEN_1).")
    page_count: int | None = Field(default=None, description="Total result pages reported by pagination.")
    total_available: int | None = Field(default=None, description="Total matching products reported by VkusVill.")
    has_next_page: bool = Field(default=False, description="Whether a subsequent result page exists.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[VkusvillProduct] = Field(
        default_factory=list, description="Matching products in VkusVill display order."
    )
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class VkusvillCardResponse(BaseModel):
    """Full grocery product card detail from a VkusVill product page."""

    product_id: str = Field(default="", description="Numeric VkusVill catalog ID (sku / data-xmlid).")
    slug: str = Field(default="", description="Product URL slug under /goods/<slug>/.")
    title: str = Field(default="", description="Product title from the card heading.")
    brand: str = Field(default="", description="Brand from schema.org metadata (typically 'ВкусВилл').")
    category: str = Field(default="", description="Catalog category from page breadcrumbs.")
    description: str = Field(default="", description="Bounded product description text from the card.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday single-unit retail price in roubles (per price_unit). "
            "None when absent, unparseable, or out of stock (in_stock=False) — never 0. "
            "Never carries wholesale_price_rub or card_price_rub."
        ),
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional multi-buy / bulk-tier price in roubles (VkusVill orange tag «При покупке от N шт/кг»). "
            "Not a single-unit everyday price."
        ),
    )
    wholesale_condition: str = Field(
        default="",
        description="Displayed multi-buy threshold notice for wholesale_price_rub when present.",
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional loyalty-card / «Любимый продукт» / «Зелёный ценник» price in roubles when shown.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price on unconditional sales in roubles, {MARKETPLACE_PRICE_WORDING}.",
    )
    price_unit: str = Field(
        default="",
        description="Pricing unit attached to price_rub on the card tag (e.g. 'шт', 'кг', '100 г').",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Normalized price per unit_price_unit ('кг' or 'л') in roubles: directly from VkusVill when quoted per kg/100g, "
            "or derived from everyday price_rub and package weight_g/volume_ml. None if unavailable."
        ),
    )
    unit_price_unit: str = Field(
        default="",
        description="Unit for unit_price_rub ('кг' or 'л'), empty when unit_price_rub is None.",
    )
    weight_text: str = Field(default="", description="Displayed package weight/volume string (e.g. '1 л', '~100 г').")
    weight_g: float | None = Field(default=None, description="Package mass in grams when stated; None otherwise.")
    volume_ml: float | None = Field(
        default=None, description="Package volume in millilitres when stated; None otherwise."
    )
    is_weighted: bool = Field(
        default=False,
        description="True for loose per-kg/per-100g items or variable-weight pre-cut pieces marked 'Весовой товар'.",
    )
    promo_notice: str = Field(default="", description="Displayed price/promo badge note when present.")
    in_stock: bool | None = Field(
        default=None,
        description="True for schema.org/InStock, False for OutOfStock/SoldOut, None if unknown.",
    )
    availability: str = Field(default="", description="Normalized availability label from schema.org/DOM.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale.")
    review_count: int | None = Field(
        default=None,
        description="Total buyer rating/review count reported in schema.org aggregateRating.",
    )
    composition: str = Field(default="", description="Bounded ingredient list («Состав») when published.")
    shelf_life: str = Field(default="", description="Shelf life («Годен») when published.")
    storage_conditions: str = Field(default="", description="Storage conditions («Условия хранения») when published.")
    kcal_100g: float | None = Field(default=None, description="Energy value in kcal per 100 g when published.")
    proteins_100g: float | None = Field(default=None, description="Proteins in grams per 100 g when published.")
    fats_100g: float | None = Field(default=None, description="Fats in grams per 100 g when published.")
    carbs_100g: float | None = Field(default=None, description="Carbohydrates in grams per 100 g when published.")
    url: str = Field(default="", description="Canonical product page URL on https://vkusvill.ru.")
    image: str = Field(default="", description="Primary product image URL on img.vkusvill.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class VkusvillSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for VkusVill selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class VkusvillSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for VkusVill."""

    connector: str = Field(default="vkusvill", description="Connector name.")
    checks: dict[str, VkusvillSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
