"""Typed output models for Lemana PRO (lemanapro.ru)."""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Lemana PRO search, card, and selfcheck responses.
# SCOPE: Public wire schemas with explicit dual-unit DIY pricing (per m² + per box) and zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-LEMANAPRO; M-SOURCES; R-LEMANAPRO-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics metadata with in-process TTL cache flag.
# LemanaproSpec: One normalized technical specification row from PDP characteristics.
# LemanaproProduct: One normalized DIY listing returned by lemanapro_search.
# LemanaproSearchResponse: Paginated search response envelope.
# LemanaproCardResponse: Product card detail envelope.
# LemanaproSelfcheckEntry/LemanaproSelfcheckResponse: Tri-state drift canary models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Lemana PRO response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class LemanaproSpec(BaseModel):
    """One normalized technical specification row from a Lemana PRO product card."""

    label: str = Field(default="", description="Specification description (e.g. 'Бренд', 'Толщина (мм)').")
    value: str = Field(default="", description="Normalized specification value.")


class LemanaproProduct(BaseModel):
    """One Lemana PRO DIY listing returned by ``lemanapro_search``."""

    product_id: str = Field(default="", description="Numeric Lemana PRO article id — pass to lemanapro_card.")
    title: str = Field(default="", description="Displayed product title.")
    brand: str = Field(default="", description="Manufacturer or brand name, when listed.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Primary everyday ruble price per price_unit (e.g. per 'шт.' or per 'м²' for flooring). "
            "None when unavailable or absent — never 0."
        ),
    )
    price_unit: str = Field(
        default="",
        description="Unit for price_rub (e.g. 'шт.', 'м²', 'уп.', 'м.п.', 'л', 'кг').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price per price_unit — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description=(
            "Additional selling-unit ruble price (e.g. whole box/pack price in 'кор.' for laminate quoted per 'м²'), "
            "kept strictly separate from price_rub."
        ),
    )
    secondary_price_unit: str = Field(
        default="",
        description="Unit for secondary_price_rub (e.g. 'кор.', 'уп.'), empty when absent.",
    )
    secondary_old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount price for secondary_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional Pro/club card price when shown separately; never mixed into everyday price_rub.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on 1..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Number of buyer reviews reported upstream.")
    in_stock: bool | None = Field(
        default=None,
        description="True when eligible for delivery or store pickup, False when unavailable, None when unknown.",
    )
    url: str = Field(default="", description="Canonical product URL on https://lemanapro.ru.")
    image: str = Field(default="", description="Primary product image URL on https://cdn.lemanapro.ru.")


class LemanaproSearchResponse(BaseModel):
    """Search result page from Lemana PRO rendered over Chrome CDP."""

    query: str = Field(default="", description="Trimmed search query sent to Lemana PRO.")
    sort: str = Field(
        default="default", description="Sort applied: default, price_asc, price_desc, rating, or discount."
    )
    page: int = Field(default=1, description="1-based page number.")
    tier_used: str = Field(default="cdp", description="Transport tier used: 'cdp' or 'cache'.")
    total_available: int | None = Field(
        default=None, description="Total matching listings reported upstream (productsCount)."
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist.")
    returned: int = Field(default=0, description="Number of products in items.")
    items: list[LemanaproProduct] = Field(default_factory=list, description="Products on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class LemanaproCardResponse(BaseModel):
    """Full product card detail from Lemana PRO rendered over Chrome CDP."""

    product_id: str = Field(default="", description="Numeric Lemana PRO article id.")
    title: str = Field(default="", description="Displayed product title.")
    brand: str = Field(default="", description="Manufacturer or brand name.")
    price_rub: float | None = Field(
        default=None,
        description="Primary everyday ruble price per price_unit. None when unavailable or absent — never 0.",
    )
    price_unit: str = Field(default="", description="Unit for price_rub (e.g. 'шт.', 'м²', 'кор.').")
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description="Additional selling-unit ruble price (e.g. box price in 'кор.' alongside per-m² price).",
    )
    secondary_price_unit: str = Field(default="", description="Unit for secondary_price_rub.")
    secondary_old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount price for secondary_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional Pro/club card price kept strictly separate from everyday price_rub.",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on 1..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Number of buyer reviews reported upstream.")
    in_stock: bool | None = Field(
        default=None, description="True when eligible for delivery or pickup, False when unavailable."
    )
    description: str = Field(default="", description="Plain-text marketing description.")
    specs: list[LemanaproSpec] = Field(default_factory=list, description="Normalized characteristics from PDP.")
    url: str = Field(default="", description="Canonical product URL on https://lemanapro.ru.")
    image: str = Field(default="", description="Primary product image URL on https://cdn.lemanapro.ru.")
    tier_used: str = Field(default="cdp", description="Transport tier used: 'cdp' or 'cache'.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class LemanaproSelfcheckEntry(SelfCheckEntryBase):
    """Per-family verdict for the Lemana PRO drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class LemanaproSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``lemanapro_selfcheck``."""

    connector: str = Field(default="lemanapro", description="Connector name.")
    checks: dict[str, LemanaproSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
