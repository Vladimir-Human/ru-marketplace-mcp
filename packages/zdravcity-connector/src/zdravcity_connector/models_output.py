"""Typed Pydantic output models for the Zdravcity (zdravcity.ru) online pharmacy connector.

Price-role honesty:
  - ``price_rub`` is the direct Zdravcity online warehouse order/pickup price
    (``priceTypeID="1"`` when orderable). Missing, zero, out-of-stock, or
    booking-only items leave ``price_rub=None`` — never ``0``.
  - ``booking_price_rub`` holds the separate in-pharmacy reservation price
    (``priceTypeID="7"`` or booking-only items with ``booking_only=True``).
  - Catalog facts only — zero medical advice or dosing guidance.
  - Reviewer personal usernames are omitted at parse time (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Zdravcity search, card, anonymized review and selfcheck schemas.
# SCOPE: Direct order vs in-pharmacy booking price separation; pharmacy pack/dosage/MNN facts; zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/ConfigDict/Field.
# LINKS: M-ZDRAVCITY-MODELS; M-ZDRAVCITY; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# ZdravcitySearchItemOut: One Zdravcity search hit with order vs booking price separation and MNN list.
# ZdravcitySearchResponse: Paginated Zdravcity search results.
# ZdravcityReviewOut: One anonymized buyer review (username omitted per R-NO-PERSONAL-DATA).
# ZdravcityCardResponse: Full Zdravcity product card catalog facts and anonymized reviews.
# ZdravcitySelfcheckEntry / ZdravcitySelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Zdravcity carries the shared provenance envelope unchanged."""


class ZdravcitySearchItemOut(BaseModel):
    sku: str = Field(default="", description="Numeric Zdravcity SKU code.")
    alias: str = Field(
        default="",
        description="Canonical product slug under /p_<alias>.html — pass to zdravcity_card for full detail.",
    )
    title: str = Field(
        default="", description="Full product title preserving dosage, release form and pack count verbatim."
    )
    dosage: str | None = Field(default=None, description="Explicit dosage parsed from the title when present.")
    release_form: str | None = Field(
        default=None, description="Explicit release form parsed from the title when present."
    )
    pack_count: int | None = Field(
        default=None, description="Explicit numeric unit count per pack parsed from the title when present."
    )
    active_substances: list[str] = Field(
        default_factory=list, description="Active substance(s) (МНН / INN) reported by Zdravcity."
    )
    brand: str | None = Field(default=None, description="Brand label when provided.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Direct Zdravcity online warehouse order/pickup price in RUB (priceTypeID='1' when orderable). "
            "None when booking-only, out of stock, or absent — never 0."
        ),
    )
    booking_price_rub: float | None = Field(
        default=None,
        description="In-pharmacy reservation price in RUB (separate from online warehouse order price); None when absent.",
    )
    booking_only: bool = Field(
        default=False,
        description="True when the item cannot be ordered from Zdravcity's warehouse and is available for pharmacy booking only.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when available for online order or pharmacy booking, False when unavailable, else None.",
    )
    available_for_order: bool | None = Field(
        default=None, description="Whether direct Zdravcity warehouse ordering is currently available."
    )
    available_for_booking: bool | None = Field(
        default=None, description="Whether in-pharmacy reservation is currently available."
    )
    expiration_date: str | None = Field(
        default=None, description="Earliest batch expiration date ISO string when published by Zdravcity."
    )
    url: str | None = Field(default=None, description="Canonical https://zdravcity.ru/p_<alias>.html URL.")
    image_url: str | None = Field(default=None, description="Product image URL when provided.")


class ZdravcitySearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Zdravcity.")
    page: int = Field(default=1, description="1-based result page number.")
    pages_count: int | None = Field(default=None, description="Total result pages reported by Zdravcity.")
    total: int | None = Field(default=None, description="Total matching catalog products reported by Zdravcity.")
    region_label: str | None = Field(default=None, description="Region label shown on the queried Zdravcity page.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[ZdravcitySearchItemOut] = Field(
        default_factory=list, description="Matching Zdravcity pharmacy catalog items."
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class ZdravcityReviewOut(BaseModel):
    rating: float | None = Field(default=None, description="Review star rating on a 0..5 scale.")
    date: str | None = Field(default=None, description="Review timestamp string when provided.")
    text: str | None = Field(default=None, description="Review commentary (personal author username omitted).")


class ZdravcityCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    sku: str = Field(default="", description="Numeric Zdravcity SKU code.")
    alias: str = Field(default="", description="Canonical slug under /p_<alias>.html.")
    title: str = Field(
        default="", description="Full product title preserving dosage, release form and pack count verbatim."
    )
    dosage: str | None = Field(default=None, description="Explicit dosage parsed from the title when present.")
    release_form: str | None = Field(
        default=None, description="Explicit release form parsed from the title when present."
    )
    pack_count: int | None = Field(
        default=None, description="Explicit numeric unit count per pack parsed from the title when present."
    )
    active_substances: list[str] = Field(
        default_factory=list, description="Active substance(s) (МНН / INN) reported by Zdravcity."
    )
    brand: str | None = Field(default=None, description="Brand label when present.")
    manufacturer: str | None = Field(default=None, description="Manufacturer display string from the catalog.")
    country: str | None = Field(default=None, description="Country of manufacture.")
    prescription_required: bool | None = Field(
        default=None,
        description="Upstream catalog dispensing flag: True if prescription-only, False if OTC, None if unstated.",
    )
    is_vital: bool | None = Field(
        default=None, description="Whether the catalog marks the product on the ЖНВЛП essential-medicines list."
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Direct Zdravcity online warehouse order/pickup price in RUB. "
            "None when booking-only, out of stock, or absent — never 0."
        ),
    )
    booking_price_rub: float | None = Field(
        default=None,
        description="In-pharmacy reservation price in RUB (separate from warehouse order price); None when absent.",
    )
    booking_only: bool = Field(
        default=False,
        description="True when only in-pharmacy reservation is offered (no direct warehouse delivery/order).",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None, description="True when orderable or bookable with positive stock, False when OOS, else None."
    )
    available_for_order: bool | None = Field(
        default=None, description="Whether direct warehouse ordering is available."
    )
    available_for_booking: bool | None = Field(
        default=None, description="Whether in-pharmacy reservation is available."
    )
    expiration_date: str | None = Field(default=None, description="Batch expiration date string when published.")
    rating: float | None = Field(default=None, description="Product star rating on a 0..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Buyer review count when reported.")
    url: str | None = Field(default=None, description="Canonical https://zdravcity.ru/p_<alias>.html URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL.")
    reviews: list[ZdravcityReviewOut] = Field(
        default_factory=list,
        description="Anonymized buyer reviews sample (personal usernames omitted per R-NO-PERSONAL-DATA).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class ZdravcitySelfcheckEntry(SelfCheckEntryBase):
    """One Zdravcity selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class ZdravcitySelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Zdravcity connector."""

    connector: str = Field(default="zdravcity", description="Connector name.")
    checks: dict[str, ZdravcitySelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
