"""Typed output models for Maxidom (www.maxidom.ru)."""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Maxidom search, card, and selfcheck responses.
# SCOPE: Public wire schemas with explicit DIY unit pricing and zero personal-data fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-MAXIDOM; M-SOURCES; R-MAXIDOM-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics metadata with in-process TTL cache flag.
# MaxidomSpec: One normalized product specification row.
# MaxidomProduct: One normalized DIY listing returned by maxidom_search.
# MaxidomSearchResponse: Paginated search response envelope.
# MaxidomCardResponse: Full product card detail envelope.
# MaxidomSelfcheckEntry/MaxidomSelfcheckResponse: Tri-state drift canary models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Maxidom response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class MaxidomSpec(BaseModel):
    """One normalized specification row from a Maxidom product card."""

    label: str = Field(default="", description="Specification property label (e.g. 'Мощность', 'В упаковке').")
    value: str = Field(default="", description="Normalized specification value.")


class MaxidomProduct(BaseModel):
    """One Maxidom DIY listing returned by ``maxidom_search``."""

    product_id: str = Field(default="", description="Maxidom numeric product code ('Код') — pass to maxidom_card.")
    title: str = Field(default="", description="Product title as listed by Maxidom.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current everyday ruble price per price_unit. None when out of stock or absent — never 0. "
            "Loyalty card discounts are excluded."
        ),
    )
    price_unit: str = Field(
        default="",
        description="Selling unit for price_rub (e.g. 'шт.', 'уп.', 'м²', 'м.п.', 'л', 'кг').",
    )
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
        description="Secondary per-m² / unit ruble price when Maxidom displays a visible metre price alongside pack price.",
    )
    secondary_price_unit: str = Field(
        default="", description="Unit for secondary_price_rub (e.g. 'м²'), empty when absent."
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional Maxidom card/club price when shown separately; never mixed into everyday price_rub.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when in stock ('В наличии'), False when unavailable/out of stock, None when unknown.",
    )
    availability_text: str = Field(default="", description="Raw availability label shown on Maxidom.")
    brief_specs: list[MaxidomSpec] = Field(default_factory=list, description="Short specs listed on the search tile.")
    url: str = Field(default="", description="Canonical product URL on https://www.maxidom.ru.")
    image: str = Field(default="", description="Primary product image URL on https://www.maxidom.ru.")


class MaxidomSearchResponse(BaseModel):
    """Paginated search result page from Maxidom."""

    query: str = Field(default="", description="Trimmed search query sent to Maxidom.")
    page: int = Field(default=1, description="1-based page number.")
    total_available: int | None = Field(default=None, description="Total matching listings reported upstream.")
    has_next_page: bool = Field(default=False, description="Whether additional pages exist.")
    returned: int = Field(default=0, description="Number of products in items.")
    items: list[MaxidomProduct] = Field(default_factory=list, description="Products on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class MaxidomCardResponse(BaseModel):
    """Full product card detail from Maxidom (www.maxidom.ru)."""

    product_id: str = Field(default="", description="Maxidom numeric product code ('Код товара').")
    mpn: str = Field(default="", description="Manufacturer article ('Артикул'), when listed.")
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Manufacturer or brand name.")
    category: str = Field(default="", description="Catalog category name reported upstream.")
    price_rub: float | None = Field(
        default=None,
        description="Current everyday ruble price per price_unit. None when out of stock or absent — never 0.",
    )
    price_unit: str = Field(default="", description="Selling unit for price_rub (e.g. 'шт.', 'уп.', 'м²').")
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
        description="Secondary per-m² / unit ruble price when displayed separately.",
    )
    secondary_price_unit: str = Field(default="", description="Unit for secondary_price_rub.")
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional Maxidom card/club price kept strictly separate from everyday price_rub.",
    )
    in_stock: bool | None = Field(default=None, description="True when available, False when unavailable/out of stock.")
    availability_text: str = Field(default="", description="Store availability text (e.g. 'В наличии: 51 уп.').")
    specs: list[MaxidomSpec] = Field(default_factory=list, description="Technical specifications from the card table.")
    url: str = Field(default="", description="Canonical product URL on https://www.maxidom.ru.")
    image: str = Field(default="", description="Primary product image URL on https://www.maxidom.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class MaxidomSelfcheckEntry(SelfCheckEntryBase):
    """Per-family verdict for the Maxidom drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class MaxidomSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``maxidom_selfcheck``."""

    connector: str = Field(default="maxidom", description="Connector name.")
    checks: dict[str, MaxidomSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
