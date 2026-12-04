"""Pydantic output models for the Eldorado MCP connector.

Eldorado exposes regular customer prices alongside M.Club loyalty bonuses
(``bonus`` in search, ``mpoints`` on cards). Regular prices stay in
``price_rub``; loyalty bonuses stay separate in ``bonus_rubles``. Reviewer
author names and account ids are intentionally omitted (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Describe Eldorado search, card, review and selfcheck outputs with strict price and privacy invariants.
# SCOPE: Typed output models only; missing prices/counts/unrated stars stay None, never 0; no reviewer PII.
# DEPENDS: mcp_core.models,sources; Pydantic; stdlib typing.
# LINKS: M-ELDORADO; M-SOURCES; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-MARKETPLACE-PRICE-WORDING; R-COMPARE-IMAGE-URL.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics envelope with cache hit and extraction mode markers.
# EldoradoSearchItemOut/EldoradoSearchResponse: Typed search listing row and envelope.
# EldoradoReview: Anonymized buyer review without author identity.
# EldoradoCardResponse: Typed product card detail including specs, stock and embedded reviews.
# EldoradoSelfcheckCheckOut/EldoradoSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Eldorado validation metadata with cache and extraction-path markers."""

    cached: bool = Field(default=False, description="Whether this response came from the in-process TTL cache.")
    extraction: str = Field(
        default="single_fetch",
        description="Payload source decoded: 'single_fetch' (.data turbo-stream) or 'ssr_html'.",
    )


class EldoradoSearchItemOut(BaseModel):
    """One Eldorado catalog offer from the initial search chunk."""

    product_id: str = Field(default="", description="Numeric Eldorado SKU id, e.g. '400451018'.")
    title: str = Field(default="", description="Product display name.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular customer price in rubles. None when absent — never 0. "
            "M.Club bonus rubles are never subtracted from this figure."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough base price in rubles when strictly above price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage reported when old_price_rub > price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    bonus_rubles: int | None = Field(
        default=None,
        description="M.Club loyalty bonus rubles earned on purchase; informational only, never deducted from price_rub.",
    )
    rating: float | None = Field(default=None, description="Average star rating (1..5); None when unrated (never 0).")
    review_count: int | None = Field(default=None, description="Number of customer reviews/ratings.")
    is_available: bool | None = Field(
        default=None,
        description="True when maxQuantity > 0, False when maxQuantity == 0, None when absent.",
    )
    max_quantity: int | None = Field(default=None, description="Maximum purchasable quantity reported on the tile.")
    is_last_chance: bool | None = Field(default=None, description="Whether upstream flags the item as last chance.")
    url: str = Field(default="", description="Canonical eldorado.ru product URL.")
    image_url: str = Field(default="", description="Primary product thumbnail URL.")


class EldoradoSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str = Field(default="http_data", description="Fetch tier used (http_data or cache).")
    total_available: int | None = Field(default=None, description="Total matching products upstream reports.")
    count: int = Field(default=0, description="Number of items returned in this response (max 60 initial chunk).")
    items: list[EldoradoSearchItemOut] = Field(default_factory=list, description="Matching product offers.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class EldoradoReview(BaseModel):
    """One buyer review embedded on an Eldorado product card (author PII stripped)."""

    rating: int | None = Field(default=None, description="Star rating given by the reviewer (1..5).")
    date: str = Field(default="", description="Review timestamp or date string as reported upstream.")
    pros: str = Field(default="", description="Reported advantages.")
    cons: str = Field(default="", description="Reported disadvantages.")
    comment: str = Field(default="", description="Review text body.")
    votes_up: int = Field(default=0, description="Helpful votes count.")
    votes_down: int = Field(default=0, description="Unhelpful votes count.")


class EldoradoCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(default="", description="Numeric Eldorado SKU id.")
    title: str = Field(default="", description="Product display name.")
    brand: str = Field(default="", description="Brand name.")
    category: str = Field(default="", description="Leaf category name.")
    seller: str = Field(default="", description="Seller storefront name when reported.")
    description: str = Field(default="", description="Product description text when present.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular customer price in rubles. None when absent — never 0. "
            "M.Club bonus rubles are never subtracted from this figure."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough base price in rubles when strictly above price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage reported when old_price_rub > price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    bonus_rubles: int | None = Field(
        default=None,
        description="M.Club loyalty bonus rubles (mpoints); separate from price_rub.",
    )
    is_available: bool | None = Field(
        default=None,
        description="False when summary.isOutOfStock is true, True when false, None when absent.",
    )
    stock_quantity: int | None = Field(default=None, description="Reported leftovers quantity when available.")
    rating: float | None = Field(default=None, description="Average star rating (1..5); None when unrated.")
    review_count: int | None = Field(default=None, description="Number of customer reviews/ratings.")
    rating_stars: dict[int, int] = Field(
        default_factory=dict,
        description="Star rating histogram (1..5 -> count).",
    )
    reviews: list[EldoradoReview] = Field(
        default_factory=list,
        description="Embedded anonymized buyer reviews from the product payload.",
    )
    specs: dict[str, str] = Field(
        default_factory=dict,
        description="Key technical specifications extracted from the card specs blocks.",
    )
    url: str = Field(default="", description="Canonical eldorado.ru product URL.")
    image_url: str = Field(default="", description="Primary product gallery image URL.")
    tier_used: str = Field(default="http_data", description="Fetch tier used (http_data or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class EldoradoSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class EldoradoSelfcheckResponse(SelfCheckResponseBase):
    connector: str = Field(default="eldorado", description="Connector name.")
    healthy: bool | None = Field(default=None, description="Whether all required checks are healthy.")
    checks: dict[str, EldoradoSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
