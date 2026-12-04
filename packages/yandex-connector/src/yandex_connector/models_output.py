"""Typed responses for the Yandex Market connector.

Prices carry two fields on purpose. Yandex advertises a conditional price
prominently (paying with Yandex Pay, «Пэй»; earlier Yandex Plus), and quoting only
that would misstate what most people pay — so ``price_rub`` (everyday) and
``price_with_plus`` (conditional) are always reported separately.
"""
# START_MODULE_CONTRACT
# PURPOSE: Describe Yandex outputs and qualify the shown discount without claiming verified price history.
# SCOPE: Remove review author identity; preserve separate everyday/subscription prices and other public field types.
# DEPENDS: mcp_core.models/sources; Pydantic; stdlib typing.
# LINKS: R-NO-PERSONAL-DATA; M-YANDEX; M-SOURCES; R-MARKETPLACE-PRICE-WORDING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# YandexProduct/YandexSearchResponse: Describe native search offers and distinct price roles.
# YandexCardResponse/YandexReview: Describe card details, shown discount and reviews.
# MetaOut/YandexSelfcheckResponse: Preserve shared diagnostics and selfcheck outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field

# R-YANDEX-ANONYMOUS-PRICES: measured 2026-11-17, one card URL seconds apart: JSON-LD 67 449 anonymously,
# 69 895 in a browser session. The tools read Yandex without signing in.
ANONYMOUS_PRICE_NOTE = (
    "As an anonymous visitor sees it in the region Yandex assigns to the request; a signed-in browser "
    "or another delivery region can show another price or offer."
)


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Yandex reports which extraction path produced the payload.

    The SSR widget state is the richest path; ``zone`` reads the first-screen
    snippet payloads (both prices, title, sku, seller, rating — no brand) when
    the collections are missing; ``ld+json`` is a degraded fallback carrying
    far fewer fields, so a caller seeing thin data needs to know which one it
    got rather than assuming the product simply has no price.
    """

    extraction: str = Field(
        default="",
        description=(
            "How data was extracted: 'ssr' (widget state), 'zone' (first-screen snippet payloads, no brand), "
            "'ld+json' (degraded fallback, conditional Pay/Plus price only) or 'official_api'."
        ),
    )
    source_tier: str = Field(
        default="",
        description="Transport tier when opt-in official API handled the request ('official_api'), else empty.",
    )


class YandexProduct(BaseModel):
    """One Yandex Market product as it appears in search results.

    A row describes the SERP snippet's offer, which may be a different member
    of the product family than the offer a card for the same ``product_id``
    defaults to; reconcile rows with cards by ``sku_id``, not by product URL.
    """

    product_id: str = Field(default="", description="Yandex Market product id — pass to yandex_card for full detail.")
    sku_id: str = Field(
        default="",
        description=(
            "SKU id of the specific offer the SERP snippet shows. The card for the same product_id may "
            "default to a different offer of the family — compare sku_id before trusting a card price for this row."
        ),
    )
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Brand name.")
    seller: str = Field(default="", description="Seller/shop name for the displayed offer.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday price in roubles — what a buyer without a subscription pays (the price the SERP "
            "snippet's cart button charges). None when absent, never 0. The struck-through base price "
            "lives in price_old_rub, never here. " + ANONYMOUS_PRICE_NOTE
        ),
    )
    price_with_plus: float | None = Field(
        default=None,
        description=(
            "Yandex's conditional price: paying with Yandex Pay (the page's «Пэй» price, key yaBank; "
            "earlier the Yandex Plus price). Not the everyday price."
        ),
    )
    price_old_rub: float | None = Field(
        default=None,
        description=(
            "Struck-through reference price (the snippet's base/initial price), when shown. On discounted "
            "rows it can sit far above price_rub — never quote it as the price."
        ),
    )
    currency: str = Field(default="RUR", description="Currency code as reported upstream.")
    rating: float | None = Field(default=None, description="Average rating, 1..5.")
    rating_count: int | None = Field(
        default=None,
        description="Number of star ratings — not the number of written reviews, which is usually far smaller.",
    )
    in_stock: bool | None = Field(default=None, description="Whether the offer is in stock, when reported.")
    is_express: bool = Field(default=False, description="Whether express delivery is offered.")
    url: str = Field(default="", description="Canonical product page URL.")
    image: str = Field(default="", description="Primary product image URL.")


class YandexSearchResponse(BaseModel):
    query: str = Field(default="", description="The search query, echoed back from the page.")
    page: int | None = Field(default=None, description="Page number this response covers.")
    page_count: int | None = Field(default=None, description="Total pages available upstream.")
    total_available: int | None = Field(default=None, description="Total matches upstream reports.")
    has_next_page: bool = Field(default=False, description="Whether a further page exists.")
    returned: int = Field(default=0, description="Number of products in this response.")
    items: list[YandexProduct] = Field(default_factory=list, description="Products on this page, in display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata.")


class YandexReview(BaseModel):
    """One buyer review, as server-rendered on a product page."""

    rating: int | None = Field(default=None, description="Star rating the reviewer gave, 1..5.")
    date: str = Field(default="", description="Human-readable date as displayed (e.g. '20 июля').")
    pros: str = Field(default="", description="What the reviewer liked.")
    cons: str = Field(default="", description="What the reviewer disliked.")
    comment: str = Field(default="", description="Free-form comment body.")
    votes_up: int = Field(default=0, description="How many readers found the review helpful.")
    votes_down: int = Field(default=0, description="How many readers found it unhelpful.")
    photos: list[str] = Field(default_factory=list, description="Reviewer-uploaded photo URLs.")


class YandexCardResponse(BaseModel):
    """Full detail for one product, including its rating breakdown and reviews."""

    product_id: str = Field(default="", description="Yandex Market product id.")
    sku_id: str = Field(default="", description="SKU id of the default offer.")
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Brand name.")
    seller: str = Field(default="", description="Seller of the default offer.")
    description: str = Field(default="", description="Product description.")
    image: str = Field(default="", description="Primary product image URL.")
    price_rub: float | None = Field(
        default=None, description="Everyday price in roubles, with no payment condition. " + ANONYMOUS_PRICE_NOTE
    )
    price_with_plus: float | None = Field(
        default=None, description="Conditional price: paying with Yandex Pay («Пэй»; earlier Yandex Plus)."
    )
    price_before_discount_rub: float | None = Field(default=None, description="Pre-discount reference price.")
    discount_percent: int | None = Field(
        default=None, description=f"Discount percentage as reported upstream — {MARKETPLACE_PRICE_WORDING}."
    )
    currency: str = Field(default="RUR", description="Currency code.")
    offers_count: int | None = Field(default=None, description="How many competing offers exist for this product.")
    rating: float | None = Field(default=None, description="Average rating, 1..5.")
    rating_count: int | None = Field(default=None, description="Number of star ratings.")
    review_count: int | None = Field(default=None, description="Number of written reviews.")
    rating_stars: dict[int, int] = Field(
        default_factory=dict,
        description="Ratings per star level, 1..5 — reveals whether a 4.8 hides a cluster of 1-star complaints.",
    )
    reviews: list[YandexReview] = Field(
        default_factory=list,
        description="Server-rendered reviews (first ~13 only; the rest load over a closed API).",
    )
    url: str = Field(default="", description="Canonical product page URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata.")


class YandexSelfcheckEntry(SelfCheckEntryBase):
    detail: str = Field(default="", description="What was observed.")


class YandexSelfcheckResponse(SelfCheckResponseBase):
    connector: str = Field(default="yandex", description="Connector name.")
    checks: dict[str, YandexSelfcheckEntry] = Field(default_factory=dict, description="Per-page-type results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="TTL cache counters for this process.")


# END_BLOCK_OUTPUT_MODELS
