"""Typed output models for the Auchan (auchan.ru) grocery connector.

Grocery price-truth invariants:
  - ``price_rub`` is the everyday non-card retail price in roubles for packaged
    items (``price_unit="per_item"``) or per-kilogram weighed items
    (``price_unit="per_kg"``). Missing, zero, or out-of-stock prices are ``None``,
    never ``0``.
  - Per-100g weighed deli quotes (``price.per == "weight_100g"``) NEVER populate
    ``price_rub`` so a 100g slice is never mistaken for a whole package; they
    populate ``price_per_100g_rub`` and normalized per-kg ``unit_price_rub``.
  - Conditional loyalty-card discounts («Карта АШАН», ``discount.is_pl_discount``)
    NEVER overwrite ``price_rub``; the card price stays in ``card_price_rub``
    (or ``card_price_per_100g_rub`` for per-100g deli items) while the regular
    non-card price stays in ``price_rub`` (or ``price_per_100g_rub``).
  - Loyalty cashback percentages and progressive multi-unit discounts stay in
    separate fields and are never deducted from ``price_rub``.
  - ``old_price_rub`` and ``discount_percent`` carry ``MARKETPLACE_PRICE_WORDING``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for Auchan.
# SCOPE: Public Pydantic output schemas with grocery price/unit separation and zero personal fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-AUCHAN; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA; R-GROCERY-LOCATION.evidence.
#        R-AUCHAN-CONNECTOR.prices; R-COMPARE-BASKET.lines.
# KEYWORDS: package_display, conflicting labels, range endpoints.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# AuchanSpecOut: One product specification label/value pair.
# AuchanNutritionOut: Per-100g nutrition block (kcal, proteins, fats, carbohydrates).
# AuchanProductOut: Separate regular/card/deli/unit prices and retain rejected pack evidence internally.
# AuchanSearchResponse: Search response with match counter and validation metadata.
# AuchanCardResponse: Full product detail including nutrition, specs, EAN, and store availability.
# AuchanSelfcheckEntry/AuchanSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for Auchan API responses."""

    extraction: str = Field(
        default="",
        description="API route used: 'v1_search' (POST /v1/search) or 'v1_product_detail' (GET /v1/catalog/product-detail).",
    )


class AuchanSpecOut(BaseModel):
    """One product characteristic pair shown on an Auchan card."""

    label: str = Field(default="", description="Characteristic title (e.g. 'Жирность, %', 'Страна производства').")
    value: str = Field(default="", description="Characteristic value text.")


class AuchanNutritionOut(BaseModel):
    """Per-100g nutritional facts reported by Auchan."""

    calories_kcal: float | None = Field(default=None, description="Energy value in kcal per 100g when stated.")
    proteins_g: float | None = Field(default=None, description="Proteins in grams per 100g when stated.")
    fats_g: float | None = Field(default=None, description="Fats in grams per 100g when stated.")
    carbohydrates_g: float | None = Field(default=None, description="Carbohydrates in grams per 100g when stated.")


class AuchanProductOut(BaseModel):
    """One Auchan catalog or search product row."""

    quoted_store_id: int | None = Field(default=None, exclude=True, description="Stock row storeId, not merchantId.")
    ambiguous_pack: bool = Field(default=False, exclude=True, repr=False)
    offer_id: str = Field(default="", description="Store-scoped Auchan offer identifier.")
    product_id: str = Field(default="", description="Global Auchan catalog product identifier.")
    code: str = Field(default="", description="URL slug under /product/<code>/ — pass to auchan_card for full detail.")
    gima_id: str = Field(default="", description="Auchan internal article code (gimaId).")
    title: str = Field(default="", description="Product title as listed by Auchan.")
    brand: str = Field(default="", description="Brand label when stated by Auchan.")
    category: str = Field(default="", description="Leaf grocery category path label.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday non-card retail price in roubles for packaged ('per_item') or per-kilogram ('per_kg') items. "
            "None for per-100g weighed deli quotes (check price_per_100g_rub/unit_price_rub), card-only items lacking "
            "a regular price, out-of-stock, or missing/zero values — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Auchan loyalty-card price («Карта АШАН», discount.is_pl_discount=true) in roubles for "
            "packaged or per-kg items. Not the everyday price."
        ),
    )
    price_per_100g_rub: float | None = Field(
        default=None,
        description=(
            "Everyday non-card price per 100g in roubles for weighed deli items (price_unit='per_100g'). "
            "Kept separate from price_rub so per-100g deli quotes are never mistaken for whole packages."
        ),
    )
    card_price_per_100g_rub: float | None = Field(
        default=None,
        description="Conditional «Карта АШАН» per-100g price in roubles for weighed deli items when shown.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=(
            f"Struck-through reference price in roubles on open (non-card) promotions, {MARKETPLACE_PRICE_WORDING}. "
            "Never quote as the price."
        ),
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Open (non-card) promo discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    cashback_percent: float | None = Field(
        default=None,
        description="Auchan loyalty cashback percentage in bonus points when shown (never deducted from price_rub).",
    )
    progressive_discount_min_qty: int | None = Field(
        default=None,
        description="Minimum quantity for a conditional multi-unit progressive discount badge when shown.",
    )
    progressive_discount_percent: float | None = Field(
        default=None,
        description="Conditional multi-unit progressive discount percentage from progressive_discount_min_qty units.",
    )
    unit: str = Field(default="", description="Upstream pricing unit label: 'шт', 'кг', or '100г'.")
    price_unit: str = Field(
        default="",
        description="Normalized pricing basis: 'per_item', 'per_kg', or 'per_100g'.",
    )
    basket_step: float | None = Field(
        default=None,
        description="Minimum cart increment (1.0 for pieces, or kg fraction such as 0.25 for weighed deli goods).",
    )
    package_display: str = Field(
        default="",
        description="Raw upstream package weight/volume display string (e.g. '950 мл', '250 г').",
    )
    weight_g: int | None = Field(
        default=None,
        description="Packaged net weight in grams when unambiguously stated by upstream.",
    )
    volume_ml: int | None = Field(
        default=None,
        description="Packaged liquid volume in millilitres when unambiguously stated by upstream.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Normalized everyday price per 1 kg (unit_price_basis='per_kg') or per 1 L ('per_l'), "
            "derived strictly from unambiguous weight/volume or weighed-unit pricing."
        ),
    )
    unit_price_basis: str = Field(
        default="",
        description="Denominator for unit_price_rub: 'per_kg', 'per_l', or '' when not calculable.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when active and available at the queried Auchan store, False when unavailable/zero stock, None if unknown.",
    )
    stock_qty: float | None = Field(
        default=None,
        description="Reported available stock quantity at the store (pieces, or kilograms for weighed goods).",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    review_count: int | None = Field(
        default=None,
        description="Total buyer rating/review count reported by Auchan.",
    )
    is_private_label: bool = Field(
        default=False,
        description="True when Auchan marks the item as an Auchan private-label brand.",
    )
    url: str = Field(default="", description="Canonical product page URL on https://www.auchan.ru.")
    image: str = Field(default="", description="Primary product image URL.")


class AuchanSearchResponse(BaseModel):
    """Search result from Auchan /v1/search."""

    query: str = Field(default="", description="Search query as sent to Auchan.")
    merchant_id: int = Field(
        default=3, description="Auchan hypermarket merchantId queried (default 3 = Moscow Marfino)."
    )
    total_available: int | None = Field(default=None, description="Total matching products reported by Auchan.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[AuchanProductOut] = Field(
        default_factory=list, description="Matching products in Auchan display order."
    )
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class AuchanCardResponse(BaseModel):
    """Full product card detail from Auchan /v1/catalog/product-detail."""

    offer_id: str = Field(default="", description="Store-scoped Auchan offer identifier.")
    product_id: str = Field(default="", description="Global Auchan catalog product identifier.")
    code: str = Field(default="", description="Product URL slug under /product/<code>/.")
    gima_id: str = Field(default="", description="Auchan internal article code (gimaId).")
    ean: str = Field(default="", description="Primary EAN/barcode reported by Auchan.")
    merchant_id: int = Field(default=3, description="Auchan hypermarket merchantId queried.")
    quoted_store_id: int | None = Field(default=None, exclude=True, description="Stock node, not merchantId.")
    title: str = Field(default="", description="Product title from the card.")
    brand: str = Field(default="", description="Brand label from the card.")
    category: str = Field(default="", description="Category breadcrumb path.")
    description: str = Field(default="", description="Bounded product description text.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday non-card retail price in roubles for packaged ('per_item') or per-kilogram ('per_kg') items. "
            "None for per-100g weighed deli quotes (see price_per_100g_rub/unit_price_rub), card-only items lacking "
            "a regular price, out-of-stock, or missing/zero values — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional «Карта АШАН» (discount.is_pl_discount=true) price in roubles for packaged/per-kg items.",
    )
    price_per_100g_rub: float | None = Field(
        default=None,
        description="Everyday non-card per-100g price in roubles for weighed deli items (price_unit='per_100g').",
    )
    card_price_per_100g_rub: float | None = Field(
        default=None,
        description="Conditional «Карта АШАН» per-100g price in roubles for weighed deli items when shown.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles on open (non-card) promotions, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Open (non-card) promo discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    cashback_percent: float | None = Field(
        default=None,
        description="Auchan loyalty cashback percentage in bonus points when shown (never deducted from price_rub).",
    )
    progressive_discount_min_qty: int | None = Field(
        default=None,
        description="Minimum quantity for a conditional multi-unit progressive discount badge when shown.",
    )
    progressive_discount_percent: float | None = Field(
        default=None,
        description="Conditional multi-unit progressive discount percentage from progressive_discount_min_qty units.",
    )
    unit: str = Field(default="", description="Upstream pricing unit label: 'шт', 'кг', or '100г'.")
    price_unit: str = Field(default="", description="Normalized pricing basis: 'per_item', 'per_kg', or 'per_100g'.")
    basket_step: float | None = Field(
        default=None, description="Minimum cart increment (pieces, or kg for weighed goods)."
    )
    weight_g: int | None = Field(default=None, description="Packaged net weight in grams when unambiguously stated.")
    volume_ml: int | None = Field(
        default=None, description="Packaged liquid volume in millilitres when unambiguously stated."
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Normalized everyday price per 1 kg ('per_kg') or per 1 L ('per_l') when unambiguously calculable.",
    )
    unit_price_basis: str = Field(default="", description="Denominator for unit_price_rub: 'per_kg', 'per_l', or ''.")
    in_stock: bool | None = Field(
        default=None,
        description="True when active and available at the queried store, False when unavailable/zero stock, None if unknown.",
    )
    stock_qty: float | None = Field(default=None, description="Available stock quantity at the queried store.")
    available_stores_count: int | None = Field(
        default=None,
        description="Count of Auchan stores carrying positive stock in the detail payload when reported.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    review_count: int | None = Field(default=None, description="Total buyer rating/review count reported by Auchan.")
    is_private_label: bool = Field(default=False, description="True when marked as an Auchan private-label brand.")
    nutrition: AuchanNutritionOut | None = Field(
        default=None,
        description="Per-100g energy and macronutrient breakdown when reported.",
    )
    specs: list[AuchanSpecOut] = Field(
        default_factory=list,
        description="Key product specifications (capped at 40 entries).",
    )
    url: str = Field(default="", description="Canonical product page URL on https://www.auchan.ru.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class AuchanSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for Auchan selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class AuchanSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for Auchan."""

    connector: str = Field(default="auchan", description="Connector name.")
    checks: dict[str, AuchanSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
