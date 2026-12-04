"""Pydantic output models for the M.Video MCP connector.

M.Video advertises M.Club bonus rubles alongside the regular price. Regular
prices stay in ``price_rub``; loyalty bonuses stay in ``bonus_rubles`` and are
never subtracted from or substituted for ``price_rub``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Describe M.Video search, card and selfcheck outputs with strict regular-vs-bonus price separation.
# SCOPE: Typed output models only; missing prices and counts stay None, never 0.
# DEPENDS: mcp_core.models,sources; Pydantic; stdlib typing.
# LINKS: M-MVIDEO; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-COMPARE-IMAGE-URL.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics envelope with cache hit marker.
# MvideoSearchItemOut/MvideoSearchResponse: Typed search listing row and envelope.
# MvideoCardResponse: Typed product card detail including specs and stock flags.
# MvideoSelfcheckCheckOut/MvideoSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """M.Video validation metadata with cache-hit flag."""

    cached: bool = Field(default=False, description="Whether this response came from the in-process TTL cache.")


class MvideoSearchItemOut(BaseModel):
    """One M.Video catalog offer assembled from BFF details and prices."""

    product_id: str = Field(default="", description="Numeric M.Video product id (SKU), e.g. '400839571'.")
    title: str = Field(default="", description="Product display name.")
    brand: str = Field(default="", description="Brand name when reported upstream.")
    seller: str = Field(
        default="",
        description="Third-party marketplace seller name when listed; empty when sold directly by M.Video or absent.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular price in rubles (BFF salePrice, or basePrice if salePrice is absent). "
            "None when absent — never 0. M.Club bonus rubles are never subtracted from this figure."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough base price in rubles when strictly above price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage computed when old_price_rub > price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    bonus_rubles: int | None = Field(
        default=None,
        description="M.Club loyalty bonus rubles earned on purchase; informational only, never deducted from price_rub.",
    )
    rating: float | None = Field(default=None, description="Average star rating (1..5); None when unrated.")
    review_count: int | None = Field(default=None, description="Number of customer reviews/ratings.")
    is_available: bool | None = Field(
        default=None,
        description="False when status.soldOut is true, True when soldOut is false, None when status is absent.",
    )
    is_showcase: bool | None = Field(
        default=None,
        description="True when status.showCase flags a floor/display unit.",
    )
    available_only_in_store: bool | None = Field(
        default=None,
        description="True when upstream restricts purchase to physical retail stores.",
    )
    url: str = Field(default="", description="Canonical mvideo.ru product URL.")
    image_url: str = Field(default="", description="Primary product image URL on img.mvideo.ru.")


class MvideoSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str = Field(default="http_bff", description="Fetch tier used (http_bff or cache).")
    total_available: int | None = Field(default=None, description="Total matching products upstream reports.")
    offset: int = Field(default=0, description="Pagination offset requested.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[MvideoSearchItemOut] = Field(default_factory=list, description="Matching product offers.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class MvideoCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(default="", description="Numeric M.Video product id (SKU).")
    title: str = Field(default="", description="Product display name.")
    brand: str = Field(default="", description="Brand name.")
    model_name: str = Field(default="", description="Model designation when reported.")
    category: str = Field(default="", description="Leaf category name.")
    seller: str = Field(
        default="",
        description="Third-party marketplace seller name when present; empty for first-party or absent seller.",
    )
    description: str = Field(default="", description="Product description text when present.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular price in rubles (BFF salePrice, or basePrice if salePrice is absent). "
            "None when absent — never 0. M.Club bonus rubles are never subtracted from this figure."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough base price in rubles when strictly above price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage computed when old_price_rub > price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    bonus_rubles: int | None = Field(
        default=None,
        description="M.Club loyalty bonus rubles earned on purchase; separate from price_rub.",
    )
    rating: float | None = Field(default=None, description="Average star rating (1..5); None when unrated.")
    review_count: int | None = Field(default=None, description="Number of customer reviews/ratings.")
    is_available: bool | None = Field(
        default=None,
        description="False when status.soldOut is true, True when soldOut is false, None when status is absent.",
    )
    is_showcase: bool | None = Field(default=None, description="True when status.showCase flags a display unit.")
    available_only_in_store: bool | None = Field(
        default=None,
        description="True when available only in physical retail stores.",
    )
    is_prepayment: bool | None = Field(default=None, description="True when online prepayment is required.")
    used_product_type: str = Field(
        default="",
        description="Non-empty when upstream marks the item as used/refurbished/markdown.",
    )
    properties: dict[str, str] = Field(
        default_factory=dict,
        description="Key technical specifications extracted from properties.key.",
    )
    url: str = Field(default="", description="Canonical mvideo.ru product URL.")
    image_url: str = Field(default="", description="Primary product image URL on img.mvideo.ru.")
    tier_used: str = Field(default="http_bff", description="Fetch tier used (http_bff or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class MvideoSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class MvideoSelfcheckResponse(SelfCheckResponseBase):
    connector: str = Field(default="mvideo", description="Connector name.")
    healthy: bool | None = Field(default=None, description="Whether all required checks are healthy.")
    checks: dict[str, MvideoSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
