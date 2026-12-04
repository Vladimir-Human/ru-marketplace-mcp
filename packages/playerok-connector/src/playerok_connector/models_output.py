"""Pydantic output models for the Playerok.com MCP connector.

Playerok is a digital & gaming C2C marketplace whose public web client reads:
  - ``POST https://api.playerok.com/v1/catalog/items`` — catalog search
  - ``POST https://playerok.com/graphql`` — single-item product card

Personal seller usernames, user ids, avatars, profile URLs and buyer reviews
are never exposed (``R-NO-PERSONAL-DATA``). Only aggregate ``seller_rating``
(``None`` when unrated) and ``seller_review_count`` appear. Non-RUB quotes
populate ``price_native`` + ``currency`` and leave ``price_rub=None``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Playerok search, product card and tri-state selfcheck schemas without personal data.
# SCOPE: Digital C2C price/currency/discount/delivery/availability/aggregate-rating models; zero personal fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-PLAYEROK-MODELS; M-PLAYEROK; M-PLAYEROK-PARSER; M-MODELS; M-SOURCES; R-PLAYEROK-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-MARKETPLACE-PRICE-WORDING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# PlayerokSearchItemOut: One catalog listing hit with delivery/category clarity and aggregate seller stats.
# PlayerokSearchResponse: Cursor-paged Playerok catalog search output.
# PlayerokAttrOut: One structured listing attribute row (label + value).
# PlayerokCardResponse: Full listing card with verified id/slug, ItemStatus availability and delivery terms.
# PlayerokSelfcheckEntry / PlayerokSelfcheckResponse: Tri-state CLI-only drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from typing import Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Playerok carries the shared provenance envelope unchanged."""


class PlayerokSearchItemOut(BaseModel):
    item_id: str = Field(default="", description="Playerok item UUID (accepted by playerok_card).")
    slug: str = Field(default="", description="Playerok URL product slug (accepted by playerok_card).")
    title: str | None = Field(default=None, description="Seller-authored listing title.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current buyer-payable price in genuine RUB only. None for non-RUB quotes (USD/EUR/UAH/KZT), "
            "missing, zero or invalid prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description="Current buyer-payable price in the quote's native currency (matches price_rub when RUB); never 0.",
    )
    currency: str | None = Field(
        default=None,
        description="ISO-4217 currency code of the displayed quote ('RUB', 'USD', 'EUR', 'UAH', 'KZT'), else None.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=(
            f"Original pre-discount price in RUB (from rawPrice when strictly above price_rub), else None — "
            f"{MARKETPLACE_PRICE_WORDING}."
        ),
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Derived integer discount percent when old_price_rub > price_rub, else None — {MARKETPLACE_PRICE_WORDING}.",
    )
    game: str | None = Field(default=None, description="Game or application title reported by Playerok.")
    game_slug: str | None = Field(default=None, description="Canonical Playerok game slug (e.g. 'minecraft', 'steam').")
    game_type: str | None = Field(
        default=None, description="Upstream catalog group ('GAME', 'APPLICATION', 'MOBILE_GAME')."
    )
    category: str | None = Field(
        default=None,
        description=(
            "Listing category clarifying offer kind (e.g. 'Лицензия', 'Ключи', 'Аккаунты', 'Аренда', "
            "'Пополнение баланса'). Read before comparing rentals/accounts against full keys."
        ),
    )
    category_slug: str | None = Field(default=None, description="Canonical Playerok category slug.")
    delivery_type: str | None = Field(
        default=None, description="Delivery or category kind clarifying how the digital item is fulfilled."
    )
    auto_delivery: bool | None = Field(
        default=None, description="True when Playerok marks the listing with automated instant delivery (isAutomated)."
    )
    is_official: bool | None = Field(
        default=None,
        description="True when Playerok marks the listing/seller as official (isOfficial/OFFICIAL_SELLER).",
    )
    is_verified: bool | None = Field(
        default=None, description="True when marked as an official verified seller on Playerok, else False/None."
    )
    in_stock: bool | None = Field(
        default=None,
        description="Availability signal when present on the catalog item; active search hits default True.",
    )
    deals_count: int | None = Field(default=None, description="Completed deals counter reported on the listing.")
    seller_rating: float | None = Field(
        default=None,
        description="Aggregate seller star rating on 0..5 scale when seller_review_count > 0; None when unrated.",
    )
    seller_review_count: int | None = Field(
        default=None, description="Aggregate seller testimonial count (testimonialCounter)."
    )
    seller_since: str | None = Field(
        default=None, description="Seller registration year (YYYY) only; None when absent."
    )
    url: str = Field(default="", description="Canonical https://playerok.com/products/<slug> URL.")
    image_url: str | None = Field(default=None, description="Primary listing thumbnail URL on https://i.playerok.com.")


class PlayerokSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Playerok /v1/catalog/items.")
    sort: str = Field(default="default", description="Sort order applied by Playerok.")
    count: int = Field(default=0, description="Number of listings returned on this page.")
    has_next_page: bool = Field(default=False, description="Whether Playerok reports another page via next_cursor.")
    next_cursor: str | None = Field(
        default=None, description="Opaque cursor token to pass into playerok_search(cursor=...) for the next page."
    )
    items: list[PlayerokSearchItemOut] = Field(
        default_factory=list,
        description="Matching Playerok listings (personal seller handles and avatars are never exposed).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PlayerokAttrOut(BaseModel):
    label: str = Field(description="Attribute key reported by Playerok (e.g. 'platform', 'publication').")
    value: str = Field(description="Attribute value reported by Playerok.")


class PlayerokCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    item_id: str = Field(default="", description="Verified Playerok item UUID.")
    slug: str = Field(default="", description="Verified Playerok product slug.")
    title: str | None = Field(default=None, description="Listing title authored by the seller.")
    description: str | None = Field(default=None, description="Full listing description authored by the seller.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current buyer-payable price in genuine RUB only. None for non-RUB quotes (USD/EUR/UAH/KZT), "
            "missing or zero prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description="Current buyer-payable price in the quote's native currency (matches price_rub when RUB); never 0.",
    )
    currency: str | None = Field(
        default=None,
        description="ISO-4217 currency code of the quote ('RUB', 'USD', 'EUR', 'UAH', 'KZT'), else None.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=(
            f"Original pre-discount price in RUB on active listings only (cleared to None when sold/inactive) — "
            f"{MARKETPLACE_PRICE_WORDING}."
        ),
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Derived integer discount percent on active listings only (cleared when sold/inactive) — "
            f"{MARKETPLACE_PRICE_WORDING}."
        ),
    )
    game: str | None = Field(default=None, description="Game or application title.")
    game_slug: str | None = Field(default=None, description="Canonical Playerok game slug.")
    game_type: str | None = Field(
        default=None, description="Upstream catalog group ('GAME', 'APPLICATION', 'MOBILE_GAME')."
    )
    category: str | None = Field(
        default=None, description="Listing category label (e.g. 'Лицензия', 'Ключи', 'Аренда')."
    )
    category_slug: str | None = Field(default=None, description="Canonical Playerok category slug.")
    delivery_type: str | None = Field(
        default=None,
        description="Exact fulfillment type from Playerok obtainingType (e.g. 'Аккаунт с лицензией', 'Цифровой ключ').",
    )
    delivery_note: str | None = Field(
        default=None, description="Short obtainingType explanation published by Playerok."
    )
    auto_delivery: bool | None = Field(
        default=None, description="True when Playerok marks the listing with automated instant delivery (isAutomated)."
    )
    is_official: bool | None = Field(
        default=None, description="True when seller role is OFFICIAL_SELLER, else False/None."
    )
    is_verified: bool | None = Field(
        default=None, description="True when marked as an official verified seller on Playerok, else False/None."
    )
    availability: Literal["active", "sold", "inactive", "unknown"] = Field(
        default="unknown",
        description=(
            "Listing availability derived strictly from Playerok's ItemStatus enum "
            "(APPROVED -> active, SOLD -> sold, EXPIRED/REMOVED/CLOSED/BLOCKED/etc. -> inactive), never seller text."
        ),
    )
    in_stock: bool | None = Field(
        default=None, description="True when APPROVED, False when SOLD or inactive, None when status is absent."
    )
    upstream_status: str | None = Field(default=None, description="Raw uppercase Playerok ItemStatus value.")
    seller_rating: float | None = Field(
        default=None,
        description="Aggregate seller star rating on 0..5 scale when seller_review_count > 0; None when unrated.",
    )
    seller_review_count: int | None = Field(
        default=None, description="Aggregate seller testimonial count (testimonialCounter)."
    )
    seller_since: str | None = Field(
        default=None, description="Seller registration year (YYYY) only; None when absent."
    )
    posted_at: str | None = Field(default=None, description="Listing creation timestamp (ISO-8601).")
    approved_at: str | None = Field(default=None, description="Latest approval timestamp (ISO-8601).")
    images: int = Field(default=0, description="Number of listing attachments/photos.")
    attributes: list[PlayerokAttrOut] = Field(
        default_factory=list, description="Structured item attributes (e.g. platform, publication, region)."
    )
    url: str = Field(default="", description="Canonical https://playerok.com/products/<slug> URL.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class PlayerokSelfcheckEntry(SelfCheckEntryBase):
    """One Playerok selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class PlayerokSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Playerok connector."""

    connector: str = Field(default="playerok", description="Connector name.")
    checks: dict[str, PlayerokSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
