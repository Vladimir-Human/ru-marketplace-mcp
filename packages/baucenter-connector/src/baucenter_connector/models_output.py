"""Typed output models for Baucenter (baucenter.ru)."""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Baucenter search, card, and selfcheck responses.
# SCOPE: Public wire schemas with explicit dual-unit DIY pricing (main vs pack/liter) and zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-BAUCENTER; M-SOURCES; R-BAUCENTER-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics metadata with in-process TTL cache flag.
# BaucenterSpec: One normalized product specification row.
# BaucenterProduct: One normalized DIY offer from search __NEXT_DATA__.
# BaucenterSearchResponse: Paginated search response envelope.
# BaucenterCardResponse: Full product card envelope merging live price/stock and specs.
# BaucenterSelfcheckEntry/BaucenterSelfcheckResponse: Tri-state drift canary models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Baucenter response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class BaucenterSpec(BaseModel):
    """One normalized technical specification row from a Baucenter product card."""

    label: str = Field(default="", description="Specification property title (e.g. 'Тип', 'Класс износостойкости').")
    value: str = Field(default="", description="Normalized specification value.")


class BaucenterProduct(BaseModel):
    """One Baucenter DIY listing returned by ``baucenter_search``."""

    product_id: str = Field(default="", description="Baucenter numeric article code — pass to baucenter_card.")
    internal_id: str = Field(default="", description="Internal numeric catalog id reported upstream.")
    title: str = Field(default="", description="Full product title as listed by Baucenter.")
    brand: str = Field(default="", description="Manufacturer or brand name.")
    category: str = Field(default="", description="Leaf category name reported upstream.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Primary everyday ruble price per price_unit (converted from kopecks). "
            "None when out of stock or absent — never 0. Bonus points are excluded."
        ),
    )
    price_unit: str = Field(
        default="",
        description="Unit for price_rub (e.g. 'шт.', 'м²', 'упак.', 'м.п.', 'л', 'кг').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price (basePrice) when active — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description=(
            "Alternative selling-unit ruble price (e.g. whole pack price for laminate quoted per m², "
            "or per-liter price for paint buckets), kept strictly separate from price_rub."
        ),
    )
    secondary_price_unit: str = Field(
        default="",
        description="Unit for secondary_price_rub (e.g. 'упак.', 'л'), empty when absent.",
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional club/pro card price when shown separately; never mixed into everyday price_rub.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on 1..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Number of buyer reviews reported upstream.")
    in_stock: bool | None = Field(
        default=None,
        description="True when available to buy, False when unavailable/out of stock, None when unknown.",
    )
    available_type: str = Field(
        default="", description="Upstream availability channel (e.g. 'online', 'offline-wish')."
    )
    stock_qty: float | None = Field(
        default=None, description="Total available quantity in selling units, when reported."
    )
    url: str = Field(default="", description="Canonical product URL on https://baucenter.ru.")
    image: str = Field(default="", description="Primary product image URL on https://baucenter.ru.")


class BaucenterSearchResponse(BaseModel):
    """Paginated search result page from Baucenter's Next.js catalog."""

    query: str = Field(default="", description="Trimmed search query sent to Baucenter.")
    page: int = Field(default=1, description="1-based page number.")
    total_available: int | None = Field(default=None, description="Total matching listings reported upstream.")
    has_next_page: bool = Field(default=False, description="Whether additional pages exist.")
    returned: int = Field(default=0, description="Number of products in items.")
    items: list[BaucenterProduct] = Field(default_factory=list, description="Products on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class BaucenterCardResponse(BaseModel):
    """Full product card detail from Baucenter (live price/stock + technical specifications)."""

    product_id: str = Field(default="", description="Baucenter numeric article code.")
    internal_id: str = Field(default="", description="Internal numeric catalog id.")
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Manufacturer or brand name.")
    price_rub: float | None = Field(
        default=None,
        description="Current everyday ruble price per price_unit. None when out of stock or absent — never 0.",
    )
    price_unit: str = Field(default="", description="Unit for price_rub (e.g. 'шт.', 'м²', 'упак.').")
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when active — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description="Alternative selling-unit ruble price (e.g. pack price vs per-m² price).",
    )
    secondary_price_unit: str = Field(default="", description="Unit for secondary_price_rub.")
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional club/pro card price kept strictly separate from everyday price_rub.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on 1..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Number of buyer reviews reported upstream.")
    in_stock: bool | None = Field(default=None, description="True when available, False when out of stock.")
    available_type: str = Field(
        default="", description="Upstream availability channel (e.g. 'online', 'offline-wish')."
    )
    stock_qty: float | None = Field(default=None, description="Total available quantity in selling units.")
    weight_kg: float | None = Field(default=None, description="Package weight in kilograms, when listed.")
    dimensions_mm: str = Field(default="", description="Package dimensions in mm, when listed.")
    category_path: list[str] = Field(default_factory=list, description="Catalog breadcrumb category names.")
    description: str = Field(default="", description="Plain-text product description.")
    specs: list[BaucenterSpec] = Field(default_factory=list, description="Normalized technical specifications.")
    url: str = Field(default="", description="Canonical product URL on https://baucenter.ru.")
    image: str = Field(default="", description="Primary product image URL on https://baucenter.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class BaucenterSelfcheckEntry(SelfCheckEntryBase):
    """Per-family verdict for the Baucenter drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class BaucenterSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``baucenter_selfcheck``."""

    connector: str = Field(default="baucenter", description="Connector name.")
    checks: dict[str, BaucenterSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
