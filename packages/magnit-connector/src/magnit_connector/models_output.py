"""Typed output models for the Magnit (magnit.ru) grocery connector.

Prices preserve grocery data truth strictly:
  - ``price_rub``: regular everyday single-unit/step price in roubles; ``None`` when absent,
    zero, out of stock, or when Magnit quotes only a «По карте» loyalty-card price. Never ``0``.
  - ``card_price_rub``: conditional «По карте» (Карта Магнит Плюс) price in roubles when shown;
    never mixed into ``price_rub``.
  - ``old_price_rub``: struck-through reference price, qualified with ``MARKETPLACE_PRICE_WORDING``.
  - Weighted produce exposes explicit ``is_weighted``, ``unit`` (e.g. ``"800г"``), ``weight_g``,
    ``unit_price_rub`` (everyday base-unit rate), ``card_unit_price_rub`` (conditional «По карте»
    base-unit rate), and ``unit_price_label`` (e.g. ``"1кг"``) so a shelf step is never disguised
    as a full-kilogram price and a loyalty rate never leaks into regular ``unit_price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for Magnit.
# SCOPE: Public Pydantic output schemas with loyalty-card price separation, weight/unit fields, and zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-MAGNIT; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA; R-GROCERY-LOCATION.evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# MagnitProduct: One Magnit search listing row with separate regular/card prices and weight/unit metadata.
# MagnitSearchResponse: Paginated search response with match totals and validation metadata.
# MagnitCardResponse: Full product card detail including brand, composition, nutrition, and specs.
# MagnitSelfcheckEntry/MagnitSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for Magnit webgate reads."""

    extraction: str = Field(
        default="",
        description="How the answer was obtained: 'webgate_v2_search' or 'webgate_v2_card'.",
    )


class MagnitProduct(BaseModel):
    """One Magnit catalog search item."""

    product_id: str = Field(default="", description="Numeric Magnit goods identifier (pass to magnit_card).")
    seo_code: str = Field(default="", description="URL slug suffix under /product/<id>-<seo_code>.")
    title: str = Field(default="", description="Product title as listed by Magnit.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit or shelf-step price in roubles without a loyalty card. "
            "None when absent, zero, out of stock, or when Magnit quotes only a 'По карте' loyalty-card price "
            "— never 0, and never mixes card_price_rub or old_price_rub."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'По карте' (Карта Магнит Плюс) loyalty-card price in roubles when the item "
            "carries Magnit's loyalty-card badge. Not an everyday price; None when absent or out of stock."
        ),
    )
    price_kind: str = Field(
        default="",
        description=(
            "Role of the quoted price: 'regular' when price_rub is an everyday non-card price, "
            "'loyalty_card' when only conditional card_price_rub ('По карте') is quoted, or '' when unpriced."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles, {MARKETPLACE_PRICE_WORDING}. Never quote as everyday price.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_weighted: bool = Field(
        default=False,
        description="True when the item is sold by weight (price_rub/card_price_rub is per shelf step in `unit`, not 1 kg).",
    )
    unit: str = Field(
        default="шт",
        description="Selling unit for the quoted price (e.g. 'шт', '800г', '1кг').",
    )
    weight_g: int | None = Field(
        default=None,
        description="Package or weighted shelf-step mass in grams when unambiguously reported by Magnit.",
    )
    volume_ml: int | None = Field(
        default=None,
        description="Package liquid volume in millilitres when unambiguously stated in the listing.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday base-unit price in roubles (e.g. per 1 kg from weighted.unitPrice) without a "
            "loyalty card. None when absent, out of stock, or when Magnit quotes only a 'По карте' loyalty-card "
            "price (see card_unit_price_rub)."
        ),
    )
    card_unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'По карте' (Карта Магнит Плюс) base-unit price in roubles (e.g. per 1 kg) on weighted "
            "loyalty-card items. Never mixed into unit_price_rub; None when regular or out of stock."
        ),
    )
    unit_price_label: str = Field(
        default="",
        description="Base unit label corresponding to unit_price_rub / card_unit_price_rub (e.g. '1кг').",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when store quantity > 0 and item is not marked missing, False when sold out, None if unknown.",
    )
    quantity: int | None = Field(
        default=None,
        description="Store stock quantity reported by Magnit (pieces, or grams for weighted items).",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    rating_count: int | None = Field(
        default=None,
        description="Count of star ratings (scoresCount), not written comments.",
    )
    review_count: int | None = Field(
        default=None,
        description="Count of written buyer comments (commentsCount).",
    )
    badges: list[str] = Field(
        default_factory=list,
        description="Promotional or loyalty badge texts shown on the item (e.g. 'По карте', '+5% с Премиум').",
    )
    store_code: str = Field(default="", description="Magnit store code that quoted this price and stock.")
    quoted_store_code: str | None = Field(default=None, exclude=True, description="Store code reported on this row.")
    url: str = Field(default="", description="Canonical product page URL on https://magnit.ru.")
    image: str = Field(default="", description="Primary product image URL.")


class MagnitSearchResponse(BaseModel):
    """Paginated search result from Magnit webgate v2."""

    query: str = Field(default="", description="Search query as sent to Magnit.")
    corrected_term: str = Field(default="", description="Query normalization returned by Magnit, if any.")
    store_code: str = Field(default="", description="Magnit store code queried.")
    offset: int = Field(default=0, description="0-based item offset sent to Magnit.")
    limit: int = Field(default=20, description="Requested maximum items per page.")
    total_available: int | None = Field(default=None, description="Total matching products reported by Magnit.")
    has_more: bool = Field(default=False, description="Whether further pages exist past this offset.")
    next_offset: int | None = Field(default=None, description="Offset for the next page when has_more is True.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[MagnitProduct] = Field(default_factory=list, description="Matching products in Magnit display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class MagnitCardResponse(BaseModel):
    """Full product card detail from Magnit webgate v2."""

    product_id: str = Field(default="", description="Numeric Magnit goods identifier.")
    seo_code: str = Field(default="", description="Product URL slug suffix.")
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Brand name from product characteristics when present.")
    manufacturer: str = Field(default="", description="Manufacturer name from product characteristics when present.")
    description: str = Field(default="", description="Bounded product description text.")
    composition: str = Field(default="", description="Ingredient list (Состав) when present.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday single-unit or shelf-step price in roubles without a loyalty card. "
            "None when absent, zero, out of stock, or 'По карте' loyalty-card-only — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional 'По карте' (Карта Магнит Плюс) loyalty-card price in roubles when shown.",
    )
    price_kind: str = Field(
        default="",
        description="'regular', 'loyalty_card', or '' when unpriced.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_weighted: bool = Field(default=False, description="True when the item is sold by weight.")
    unit: str = Field(default="шт", description="Selling unit for the quoted price (e.g. 'шт', '800г').")
    weight_g: int | None = Field(default=None, description="Package or shelf-step weight in grams when known.")
    volume_ml: int | None = Field(default=None, description="Package volume in millilitres when known.")
    unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Regular everyday base-unit price in roubles (e.g. per 1 kg) without a loyalty card. "
            "None on 'По карте' loyalty-card-only items (see card_unit_price_rub) or when OOS."
        ),
    )
    card_unit_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'По карте' (Карта Магнит Плюс) base-unit price in roubles (e.g. per 1 kg) on weighted "
            "loyalty-card items. Never mixed into unit_price_rub; None when regular or OOS."
        ),
    )
    unit_price_label: str = Field(
        default="",
        description="Base unit label for unit_price_rub / card_unit_price_rub (e.g. '1кг').",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when store quantity > 0 and isMissing is False, False when unavailable, None if unknown.",
    )
    quantity: int | None = Field(default=None, description="Reported store stock quantity.")
    pickup_only: bool | None = Field(default=None, description="True when available for store pickup only.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale.")
    rating_count: int | None = Field(default=None, description="Count of star ratings (scoresCount).")
    review_count: int | None = Field(default=None, description="Count of written comments (commentsCount).")
    badges: list[str] = Field(default_factory=list, description="Promotional/loyalty badge texts.")
    nutrition_per_100g: dict[str, str] = Field(
        default_factory=dict,
        description="Nutrition facts per 100g (Ккал, Белки, Жиры, Углеводы) when provided.",
    )
    characteristics: dict[str, str] = Field(
        default_factory=dict,
        description="Structured product characteristics (brand, weight, shelf life, etc.).",
    )
    store_code: str = Field(default="", description="Magnit store code that quoted this card.")
    quoted_store_code: str | None = Field(default=None, exclude=True, description="Store code from the card itself.")
    url: str = Field(default="", description="Canonical product page URL on https://magnit.ru.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class MagnitSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for Magnit selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class MagnitSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for Magnit."""

    connector: str = Field(default="magnit", description="Connector name.")
    checks: dict[str, MagnitSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
