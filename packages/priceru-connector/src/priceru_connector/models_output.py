"""Pydantic output models for the Price.ru MCP connector.

Price.ru is a price aggregator, so search rows distinguish multi-shop catalog
models (an aggregated ``min_price_rub``..``max_price_rub`` range across shops,
with ``price_rub=None`` because no single retail offer is selected yet) from
standalone single-shop offers (a concrete ``price_rub`` at a named store).
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Price.ru search, card, offer, review and selfcheck schemas.
# SCOPE: Honest aggregator price semantics (model range vs concrete shop offer); no personal data fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-PRICERU-MODELS; M-PRICERU; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# PriceRuSearchItemOut: One search hit — either a multi-shop model range or a concrete single-shop offer.
# PriceRuSearchResponse: Paged search results with region metadata.
# PriceRuSpecOut: One normalized specification key-value row.
# PriceRuOfferOut: One concrete retail store offer from a model's offers list or standalone offer endpoint.
# PriceRuReviewOut: One anonymized user review (author omitted per R-NO-PERSONAL-DATA).
# PriceRuCardResponse: Model card with concrete store offers or standalone single-shop offer card.
# PriceRuSelfcheckEntry / PriceRuSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from typing import Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Price.ru carries the shared provenance envelope unchanged."""


class PriceRuSearchItemOut(BaseModel):
    item_id: str = Field(
        default="",
        description=(
            "Stable handle accepted by priceru_card: numeric model id (e.g. '131846') for aggregated models, "
            "or 'offer:<id>' (e.g. 'offer:2028144774') for standalone single-shop offers."
        ),
    )
    item_type: Literal["model", "offer"] = Field(
        default="model",
        description=(
            "'model' = multi-shop aggregated catalog entry (quotes a min..max range across shops); "
            "'offer' = concrete single-shop listing with a direct store price."
        ),
    )
    title: str | None = Field(default=None, description="Product or offer title as Price.ru reports it.")
    brand: str | None = Field(default=None, description="Brand label on catalog models; None when absent.")
    category: str | None = Field(default=None, description="Category label on catalog models; None when absent.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Concrete single-shop offer price in RUB (set ONLY when item_type='offer'). "
            "Always None for aggregated 'model' rows so an unverified 'от X ₽' minimum is never mistaken "
            "for a single-retailer SKU price — inspect priceru_card for concrete shop offers. Missing is None, never 0."
        ),
    )
    min_price_rub: float | None = Field(
        default=None,
        description=(
            "Lowest listed price across shops in RUB ('от X ₽' minimum for models, or the offer price for "
            "single-shop offers). Missing is None, never 0."
        ),
    )
    max_price_rub: float | None = Field(
        default=None,
        description="Highest listed price across shops in RUB on aggregated models; None on single offers or when absent.",
    )
    avg_price_rub: float | None = Field(
        default=None,
        description="Average listed price across shops in RUB on aggregated models; None on single offers or when absent.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount price on a discounted offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percent reported on a single-shop offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_max_percent: int | None = Field(
        default=None,
        description=f"Maximum discount percent advertised among a model's shops — {MARKETPLACE_PRICE_WORDING}.",
    )
    shop_count: int | None = Field(
        default=None,
        description="Distinct retail shops carrying this model (1 for a standalone single-shop offer when known).",
    )
    offer_count: int | None = Field(
        default=None,
        description="Total offers aggregated under this model (1 for a standalone offer).",
    )
    shop_name: str | None = Field(
        default=None,
        description="Commercial retail store name on standalone 'offer' rows; None on multi-shop models (use priceru_card).",
    )
    availability: str | None = Field(
        default=None,
        description="Availability text shown on single-shop offers (e.g. 'в наличии'); None on aggregated models.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="Derived from availability on single-shop offers (True/False); None on aggregated models or unknown labels.",
    )
    condition: str | None = Field(
        default=None,
        description="Item condition from upstream offer modification attributes (e.g. 'новый', 'б/у'); None when unstated.",
    )
    rating: float | None = Field(
        default=None,
        description="Product star rating on a 0..5 scale (converted from Price.ru's 0..100 model score); None when unrated.",
    )
    review_count: int | None = Field(
        default=None,
        description="Written user review count on catalog models; None when absent.",
    )
    url: str | None = Field(
        default=None,
        description="Canonical https://price.ru/<slug>/ page URL for models; None for standalone offers.",
    )
    image_url: str | None = Field(default=None, description="Product thumbnail URL when provided.")


class PriceRuSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Price.ru.")
    region_id: int | None = Field(
        default=None, description="Price.ru region id queried (1 = Moscow, 2 = Saint Petersburg)."
    )
    page: int = Field(default=1, description="Result page number (1-based).")
    sort: str = Field(default="popularity", description="Sort order applied by Price.ru.")
    total: int | None = Field(default=None, description="Total matching catalog entries reported by Price.ru.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[PriceRuSearchItemOut] = Field(
        default_factory=list, description="Matching models and standalone offers."
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PriceRuSpecOut(BaseModel):
    label: str = Field(description="Specification title as Price.ru shows it.")
    value: str = Field(description="Specification value (including unit when supplied).")


class PriceRuOfferOut(BaseModel):
    offer_id: str = Field(description="Concrete Price.ru offer id (e.g. 'offer:1765499266').")
    title: str | None = Field(default=None, description="Offer title supplied by the merchant.")
    price_rub: float | None = Field(
        default=None,
        description="Concrete offer price in RUB at this retail store; None when missing or unparseable, never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount price for this store offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Store-advertised discount percent for this offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    shop_name: str | None = Field(default=None, description="Commercial retail store display name.")
    shop_site: str | None = Field(default=None, description="Retail store website URL when published by Price.ru.")
    proved_merchant: bool | None = Field(
        default=None, description="Whether Price.ru marks the store as a verified merchant."
    )
    merchant_rating: float | None = Field(
        default=None, description="Store rating on a 0..5 scale (shop reputation, not product rating)."
    )
    merchant_rating_grades: int | None = Field(
        default=None, description="Number of store rating grades behind merchant_rating."
    )
    availability: str | None = Field(
        default=None, description="Availability string reported by the store (e.g. 'в наличии')."
    )
    in_stock: bool | None = Field(
        default=None, description="True for explicit in-stock labels, False for explicit out-of-stock, else None."
    )
    condition: str | None = Field(
        default=None, description="Condition stated in offer attributes (e.g. 'новый', 'б/у'); None when unstated."
    )
    delivery_description: str | None = Field(default=None, description="Delivery summary shown for this offer.")
    delivery_cost_rub: float | None = Field(
        default=None,
        description="Delivery cost in RUB when explicitly numeric (0.0 for free delivery); None when absent.",
    )
    pickup_description: str | None = Field(default=None, description="Pickup availability text shown for this offer.")
    last_modified: str | None = Field(default=None, description="Last price-update date string reported by Price.ru.")


class PriceRuReviewOut(BaseModel):
    score: float | None = Field(
        default=None, description="Review rating on a 0..5 scale (converted from Price.ru's 0..100 score)."
    )
    date: str | None = Field(default=None, description="Review publication date (YYYY-MM-DD when provided).")
    pros: str | None = Field(default=None, description="Stated advantages.")
    cons: str | None = Field(default=None, description="Stated drawbacks.")
    text: str | None = Field(default=None, description="Main review commentary.")
    likes: int | None = Field(default=None, description="Helpful votes count.")
    dislikes: int | None = Field(default=None, description="Unhelpful votes count.")


class PriceRuCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    item_id: str = Field(default="", description="Resolved model id or 'offer:<id>' handle.")
    item_type: Literal["model", "offer"] = Field(
        default="model", description="'model' (catalog card + concrete store offers) or 'offer' (single store offer)."
    )
    region_id: int = Field(default=1, description="Price.ru region id queried.")
    title: str | None = Field(default=None, description="Product or offer title.")
    brand: str | None = Field(default=None, description="Brand name when present.")
    category: str | None = Field(default=None, description="Category name when present.")
    description: str | None = Field(default=None, description="Short product or offer description.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Verified concrete store price in RUB: the offer's price for single-shop offers, or the lowest "
            "priced concrete offer from the fetched store offers list for models. None when no concrete "
            "priced offer is returned (never falls back silently to an unverified aggregator range or 0)."
        ),
    )
    min_price_shop: str | None = Field(
        default=None,
        description="Commercial retail store name offering price_rub when backed by a concrete store offer.",
    )
    min_price_rub: float | None = Field(
        default=None,
        description="Lowest price across all offers reported by Price.ru in RUB; None when absent, never 0.",
    )
    max_price_rub: float | None = Field(
        default=None,
        description="Highest price across all offers reported by Price.ru in RUB; None when absent.",
    )
    avg_price_rub: float | None = Field(
        default=None,
        description="Average price across offers reported by Price.ru in RUB; None when absent.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Pre-discount price when this card is a single discounted offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percent when this card is a single discounted offer — {MARKETPLACE_PRICE_WORDING}.",
    )
    shop_count: int | None = Field(default=None, description="Distinct retail stores offering this product.")
    offer_count: int | None = Field(default=None, description="Total retail offers reported by Price.ru.")
    in_stock: bool | None = Field(
        default=None,
        description="True when at least one concrete store offer reports in-stock; False if all report out-of-stock; else None.",
    )
    condition: str | None = Field(
        default=None,
        description="Condition of the cheapest concrete offer or single offer (e.g. 'новый', 'б/у'); None when unstated.",
    )
    rating: float | None = Field(
        default=None, description="Product rating on a 0..5 scale (converted from 0..100); None when unrated."
    )
    review_count: int | None = Field(default=None, description="Total user review count reported on the model.")
    url: str | None = Field(
        default=None, description="Canonical https://price.ru/<slug>/ URL for models; None for standalone offers."
    )
    offers: list[PriceRuOfferOut] = Field(
        default_factory=list,
        description="Concrete retail store offers with store name, price, availability, delivery and condition.",
    )
    specs: list[PriceRuSpecOut] = Field(default_factory=list, description="Key product specifications.")
    reviews: list[PriceRuReviewOut] = Field(
        default_factory=list,
        description="User reviews sample when include_reviews=True (author names omitted).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PriceRuSelfcheckEntry(SelfCheckEntryBase):
    """One Price.ru selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class PriceRuSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Price.ru connector."""

    connector: str = Field(default="priceru", description="Connector name.")
    checks: dict[str, PriceRuSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
