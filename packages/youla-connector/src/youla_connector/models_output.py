"""Pydantic output models for the Youla.ru MCP connector.

Youla is a classifieds platform (``condition_on_card=True``): search rows never
state whether an item is new or used — only ``youla_card`` carries the upstream
condition attribute. Private seller names, phones and personal ids are excluded
by ``youla_connector.privacy`` (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Youla search, card, seller and selfcheck schemas without personal identity fields.
# SCOPE: Classifieds price/discount/availability/condition truth; commercial shop names only.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-YOULA-MODELS; M-YOULA; M-YOULA-PRIVACY; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-MARKETPLACE-PRICE-WORDING; R-COMPARE-CONDITION-ON-CARD.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# YoulaSearchItemOut: One classifieds search hit (prices in RUB from kopecks; no condition on search).
# YoulaSearchResponse: Cursor-paged search results.
# YoulaSellerOut: Non-personal seller reputation and commercial-only shop name.
# YoulaParamOut: One listing attribute row (label + value).
# YoulaCardResponse: Full listing card with condition, service-flag availability and deal terms.
# YoulaSelfcheckEntry / YoulaSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from typing import Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Youla carries the shared provenance envelope unchanged."""


class YoulaSearchItemOut(BaseModel):
    item_id: str = Field(default="", description="Youla 24-hex listing id (passed to youla_card).")
    title: str | None = Field(default=None, description="Listing title.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Price a buyer pays now in RUB (converted from Youla kopecks, after seller discount). "
            "None for free ('Бесплатно'), negotiable or missing prices — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Original price before seller discount in RUB, else None — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Seller discount percent when active, else None — {MARKETPLACE_PRICE_WORDING}.",
    )
    url: str = Field(default="", description="Canonical https://youla.ru/... listing URL.")
    city: str | None = Field(default=None, description="City name reported by Youla (city-level only).")
    distance_text: str | None = Field(default=None, description="Location or distance text displayed on the tile.")
    category_id: int | None = Field(default=None, description="Youla numeric category id.")
    subcategory_id: int | None = Field(default=None, description="Youla numeric subcategory id.")
    delivery_available: bool | None = Field(
        default=None, description="Whether Youla Delivery is enabled on the listing."
    )
    payment_available: bool | None = Field(default=None, description="Whether online safe payment is enabled.")
    is_promoted: bool | None = Field(default=None, description="Whether this tile is a promoted listing.")
    images: int = Field(default=0, description="Number of photos attached to the listing.")
    image_url: str | None = Field(default=None, description="Primary listing photo URL when HTTPS.")


class YoulaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Youla.")
    city_id: str = Field(default="", description="24-hex Youla city ObjectId queried (empty = all Russia).")
    sort: str = Field(default="default", description="Sort order applied by Youla.")
    count: int = Field(default=0, description="Number of listings returned on this page.")
    has_next_page: bool = Field(default=False, description="Whether Youla reports another page via next_cursor.")
    next_cursor: str | None = Field(
        default=None, description="Opaque cursor token to pass into youla_search(cursor=...) for the next page."
    )
    items: list[YoulaSearchItemOut] = Field(
        default_factory=list,
        description="Matching classifieds listings (item condition is absent on search; read youla_card).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class YoulaSellerOut(BaseModel):
    shop_name: str | None = Field(
        default=None,
        description="Commercial shop/company display name only; always None for private individuals or unknown sellers.",
    )
    is_shop: bool | None = Field(default=None, description="Whether Youla marks the seller as a commercial shop.")
    is_verified: bool | None = Field(default=None, description="Whether Youla marks the seller as verified.")
    rating_score: float | None = Field(
        default=None, description="Seller star rating on a 0..5 scale when rating_count > 0; None when unrated."
    )
    rating_count: int | None = Field(default=None, description="Number of ratings received by this seller.")
    active_items: int | None = Field(default=None, description="Seller's active listing count reported on the card.")
    sold_items: int | None = Field(
        default=None, description="Seller's completed/sold listing count reported on the card."
    )
    seller_since: str | None = Field(
        default=None, description="Registration year (YYYY) derived from date_registered; None when absent."
    )


class YoulaParamOut(BaseModel):
    label: str = Field(description="Attribute slug/key as reported by Youla.")
    value: str = Field(description="Attribute value string as reported by Youla.")


class YoulaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    item_id: str = Field(default="", description="Youla 24-hex listing id.")
    title: str | None = Field(default=None, description="Listing title.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Price a buyer pays now in RUB (converted from Youla kopecks, after seller discount). "
            "None for free, negotiable, missing or conflicting prices — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Original price before seller discount in RUB, else None — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Seller discount percent when active, else None — {MARKETPLACE_PRICE_WORDING}.",
    )
    description: str | None = Field(default=None, description="Listing description text authored by the seller.")
    city: str | None = Field(default=None, description="City name from location metadata (city-level only).")
    condition: str | None = Field(
        default=None,
        description="Item condition from upstream attribute (e.g. 'Б/у', 'Новое'); None when not stated.",
    )
    availability: Literal["active", "sold", "inactive", "unknown"] = Field(
        default="unknown",
        description=(
            "Listing status derived strictly from Youla's own boolean flags (is_published, is_sold, is_archived, "
            "is_deleted, is_blocked), never from seller text; unknown when flags are absent."
        ),
    )
    availability_evidence: list[str] = Field(
        default_factory=list, description="Exact upstream boolean flags supporting availability."
    )
    delivery_available: bool | None = Field(default=None, description="Whether Youla Delivery is offered.")
    payment_available: bool | None = Field(default=None, description="Whether online safe payment is enabled.")
    safe_deal: bool | None = Field(
        default=None,
        description="True when both payment_available and can_buy are enabled; False if disabled; else None.",
    )
    views: int | None = Field(default=None, description="Total view count reported by Youla.")
    favorites: int | None = Field(default=None, description="Number of users who favorited the listing.")
    posted_at: str | None = Field(default=None, description="Publication timestamp in UTC ISO-8601.")
    updated_at: str | None = Field(default=None, description="Last update timestamp in UTC ISO-8601.")
    images: int = Field(default=0, description="Number of photos attached to the listing.")
    params: list[YoulaParamOut] = Field(default_factory=list, description="Structured listing attributes.")
    seller: YoulaSellerOut | None = Field(
        default=None, description="Non-personal seller summary (shop_name is None for private individuals)."
    )
    url: str = Field(default="", description="Canonical https://youla.ru/... listing URL.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class YoulaSelfcheckEntry(SelfCheckEntryBase):
    """One Youla selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class YoulaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Youla connector."""

    connector: str = Field(default="youla", description="Connector name.")
    checks: dict[str, YoulaSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
