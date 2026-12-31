"""Typed output models for the Lenta (lenta.com) grocery connector.

Prices strictly separate everyday, loyalty-card («Карта №1»), and bulk-tier prices:
  - ``price_rub``: regular everyday single-unit/quantum price in roubles WITHOUT Карта №1
    (``priceRegular`` when ``isLoyaltyCardPrice=true``). ``None`` when absent, zero, or blocked/OOS — never ``0``.
  - ``card_price_rub``: conditional «Карта №1» (Карта Лента) price in roubles; never mixed into ``price_rub``.
  - ``wholesale_price_rub``: conditional multi-unit bulk-tier price (e.g. from ``quantityDiscount``) when present.
  - Weighted produce exposes explicit ``is_weighted``, ``unit`` (e.g. ``"0.7 кг"``), ``weight_g``,
    ``unit_price_rub`` (regular per 1 kg), ``card_unit_price_rub`` (Карта №1 per 1 kg), and ``unit_price_label``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for Lenta.
# SCOPE: Public Pydantic output schemas with strict regular/card/wholesale price separation, weight/unit fields, zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-LENTA; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# LentaProduct: One Lenta catalog search row with separate regular, loyalty-card, and wholesale prices.
# LentaSearchResponse: Paginated search response with match totals and validation metadata.
# LentaCardResponse: Full product card detail including brand, ingredients, nutrition, and attributes.
# LentaSelfcheckEntry/LentaSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any, Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for Lenta CDP API reads."""

    extraction: str = Field(
        default="",
        description="How the answer was obtained: 'cdp_api_search' or 'cdp_api_card'.",
    )


class LentaProduct(BaseModel):
    """One Lenta catalog search item."""

    promotion_scope: Literal["card", "quantity", "unknown"] = Field(default="unknown", exclude=True, repr=False)
    product_id: str = Field(default="", description="Numeric Lenta catalog item ID (pass to lenta_card).")
    slug: str = Field(default="", description="Product URL slug under /product/<slug>-<id>/.")
    title: str = Field(default="", description="Full product title as listed by Lenta.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit or selling-quantum price in roubles WITHOUT Карта №1. "
            "None when absent, zero, out of stock, or blocked for sale — never 0, and never mixes "
            "card_price_rub (Карта №1) or wholesale_price_rub."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'Карта №1' (Карта Лента) loyalty-card price in roubles when isLoyaltyCardPrice is true. "
            "Not an everyday price; None when absent or out of stock."
        ),
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional multi-unit bulk-tier price in roubles when Lenta offers a quantityDiscount tier. "
            "Requires buying at least wholesale_min_qty units; never mixed into price_rub."
        ),
    )
    wholesale_min_qty: int | None = Field(
        default=None,
        description="Minimum unit quantity required to qualify for wholesale_price_rub.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles on non-loyalty promos, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_weighted: bool = Field(
        default=False,
        description="True when sold by weight (price_rub/card_price_rub is per selling quantum in `unit`, not 1 kg).",
    )
    unit: str = Field(
        default="шт",
        description="Selling unit for price_rub/card_price_rub (e.g. 'шт', '0.7 кг', '1.2 кг').",
    )
    weight_g: int | None = Field(
        default=None,
        description="Package or selling-quantum weight in grams when unambiguously reported by Lenta.",
    )
    volume_ml: int | None = Field(
        default=None,
        description="Package liquid volume in millilitres when unambiguously reported by Lenta.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Regular everyday price per base unit (e.g. per 1 kg from costRegular) for weighted goods.",
    )
    card_unit_price_rub: float | None = Field(
        default=None,
        description="Conditional 'Карта №1' price per base unit (e.g. per 1 kg from cost) for weighted goods.",
    )
    unit_price_label: str = Field(
        default="",
        description="Base unit label for unit_price_rub/card_unit_price_rub (e.g. '1 кг').",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when count > 0 and not blocked for sale, False when sold out or blocked, None if unknown.",
    )
    quantity: int | None = Field(default=None, description="Reported store stock count.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    rating_count: int | None = Field(default=None, description="Number of buyer rating votes (rating.votes).")
    store_id: int | None = Field(default=None, description="Lenta store ID that quoted this price and stock.")
    url: str = Field(default="", description="Canonical product page URL on https://lenta.com.")
    image: str = Field(default="", description="Primary product image URL.")


class LentaSearchResponse(BaseModel):
    """Paginated search result from Lenta api-gateway."""

    query: str = Field(default="", description="Search query as sent to Lenta.")
    region: str = Field(default="", description="City/region domain slug active in Chrome (e.g. 'moscow').")
    offset: int = Field(default=0, description="0-based item offset sent to Lenta.")
    limit: int = Field(default=20, description="Requested maximum items per page.")
    total_available: int | None = Field(default=None, description="Total matching items reported by Lenta.")
    has_more: bool = Field(default=False, description="Whether further results exist past this offset.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[LentaProduct] = Field(default_factory=list, description="Matching products in Lenta display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class LentaCardResponse(BaseModel):
    """Full product card detail from Lenta api-gateway."""

    promotion_scope: Literal["card", "quantity", "unknown"] = Field(default="unknown", exclude=True, repr=False)
    product_id: str = Field(default="", description="Numeric Lenta catalog item ID.")
    slug: str = Field(default="", description="Product URL slug.")
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Brand name from attributes when present.")
    manufacturer: str = Field(default="", description="Manufacturer from attributes when present.")
    country: str = Field(default="", description="Country of origin from attributes when present.")
    description: str = Field(default="", description="Bounded product description text.")
    composition: str = Field(default="", description="Ingredients (Состав) from attributes when present.")
    storage_conditions: str = Field(default="", description="Storage conditions from attributes when present.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit or selling-quantum price in roubles WITHOUT Карта №1. "
            "None when absent, zero, out of stock, or blocked for sale — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional 'Карта №1' (Карта Лента) loyalty-card price in roubles when applicable.",
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description="Conditional multi-unit bulk-tier price in roubles when quantityDiscount applies.",
    )
    wholesale_min_qty: int | None = Field(
        default=None,
        description="Minimum unit quantity required for wholesale_price_rub.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles on non-loyalty promos, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_weighted: bool = Field(default=False, description="True when sold by weight.")
    unit: str = Field(default="шт", description="Selling unit for price_rub/card_price_rub.")
    weight_g: int | None = Field(default=None, description="Package or selling-quantum weight in grams.")
    volume_ml: int | None = Field(default=None, description="Package liquid volume in millilitres.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Regular everyday price per base unit (e.g. per 1 kg) for weighted goods.",
    )
    card_unit_price_rub: float | None = Field(
        default=None,
        description="Conditional 'Карта №1' price per base unit (e.g. per 1 kg) for weighted goods.",
    )
    unit_price_label: str = Field(default="", description="Base unit label (e.g. '1 кг').")
    in_stock: bool | None = Field(
        default=None,
        description="True when count > 0 and not blocked for sale, False when sold out/blocked, None if unknown.",
    )
    quantity: int | None = Field(default=None, description="Reported store stock count.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale.")
    rating_count: int | None = Field(default=None, description="Number of rating votes (rating.votes).")
    review_count: int | None = Field(default=None, description="Count of embedded buyer reviews (no reviewer PII).")
    nutrition_per_100g: dict[str, float] = Field(
        default_factory=dict,
        description="Nutrition facts per 100g (calories, protein, fat, carbs) when provided.",
    )
    attributes: dict[str, str] = Field(
        default_factory=dict,
        description="Structured product attributes (fat content, processing, quality standard, etc.).",
    )
    store_id: int | None = Field(default=None, description="Lenta store ID that quoted this card.")
    region: str = Field(default="", description="City/region domain slug active in Chrome.")
    url: str = Field(default="", description="Canonical product page URL on https://lenta.com.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class LentaSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for Lenta selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class LentaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for Lenta."""

    connector: str = Field(default="lenta", description="Connector name.")
    checks: dict[str, LentaSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
