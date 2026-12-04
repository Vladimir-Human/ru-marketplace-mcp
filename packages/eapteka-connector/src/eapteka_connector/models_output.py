"""Typed Pydantic output models for the EApteka (eapteka.ru) online pharmacy connector.

Price-role honesty:
  - ``price_rub`` is EApteka's everyday retail price in RUB. Missing, zero, or
    out-of-stock prices stay ``None`` — never ``0``.
  - ``personal_price_rub`` isolates any conditional loyalty/personal price
    shown in ``.offer-tools__personal-price-wrap``.
  - Catalog facts only — zero medical advice or dosing guidance.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed EApteka search, card and selfcheck output schemas.
# SCOPE: Everyday vs conditional personal price separation; pharmacy dosage/pack/MNN facts; zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/ConfigDict/Field.
# LINKS: M-EAPTEKA-MODELS; M-EAPTEKA; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# EaptekaSearchItemOut: One EApteka listing-card row (nav bestseller decoys excluded).
# EaptekaSearchResponse: Paginated EApteka search results.
# EaptekaCardResponse: Full EApteka product card catalog facts.
# EaptekaSelfcheckEntry / EaptekaSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """EApteka carries the shared provenance envelope unchanged."""


class EaptekaSearchItemOut(BaseModel):
    goods_id: str = Field(default="", description="Positive numeric EApteka goods id (e.g. '517876') for eapteka_card.")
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
    active_substance: str | None = Field(
        default=None, description="Active substance (МНН / INN) shown on the listing card."
    )
    brand: str | None = Field(default=None, description="Brand label shown on the listing card.")
    manufacturer: str | None = Field(default=None, description="Manufacturer and country shown on the listing card.")
    category: str | None = Field(default=None, description="Catalog category label when present.")
    prescription_required: bool | None = Field(
        default=None,
        description="Upstream catalog dispensing flag: True if prescription-only, False if OTC, None if unstated.",
    )
    price_rub: float | None = Field(
        default=None,
        description="EApteka everyday retail price in RUB. Missing, zero, or out-of-stock is None — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Advertised discount percentage — {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None, description="True when EApteka reports stock available, False when out of stock, else None."
    )
    delivery_type: str | None = Field(default=None, description="Fulfillment mode label when reported.")
    url: str | None = Field(default=None, description="Canonical https://www.eapteka.ru/goods/id<id>/ page URL.")
    image_url: str | None = Field(default=None, description="Primary product thumbnail URL.")


class EaptekaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to EApteka.")
    page: int = Field(default=1, description="1-based result page number.")
    total: int | None = Field(default=None, description="Total matching catalog products reported by EApteka.")
    has_next_page: bool = Field(default=False, description="Whether a subsequent search results page is linked.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[EaptekaSearchItemOut] = Field(
        default_factory=list, description="Matching EApteka pharmacy catalog items."
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class EaptekaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    goods_id: str = Field(default="", description="Positive numeric EApteka goods id.")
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
    active_substance: str | None = Field(
        default=None, description="Active substance (МНН / INN) shown on the product card."
    )
    brand: str | None = Field(default=None, description="Brand label from card metadata.")
    manufacturer: str | None = Field(default=None, description="Manufacturer and country from the product card.")
    category: str | None = Field(default=None, description="Catalog category label when present.")
    prescription_required: bool | None = Field(
        default=None,
        description="Upstream catalog dispensing flag: True if prescription-only, False if OTC, None if unstated.",
    )
    shelf_life_label: str | None = Field(
        default=None, description="Shelf-life indicator shown on the card (e.g. 'Длинный срок')."
    )
    price_rub: float | None = Field(
        default=None,
        description="EApteka everyday retail price in RUB. Missing, zero, or out-of-stock is None — never 0.",
    )
    personal_price_rub: float | None = Field(
        default=None,
        description="Conditional loyalty/personal price in RUB when separately shown; never mixed into price_rub.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Advertised discount percentage — {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None, description="True when EApteka reports stock available, False when out of stock, else None."
    )
    delivery_type: str | None = Field(default=None, description="Fulfillment mode label when reported.")
    rating: float | None = Field(
        default=None, description="Average buyer star rating on a 0..5 scale; None when unrated (never 0)."
    )
    review_count: int | None = Field(default=None, description="Buyer review count when reported.")
    url: str | None = Field(default=None, description="Canonical https://www.eapteka.ru/goods/id<id>/ page URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class EaptekaSelfcheckEntry(SelfCheckEntryBase):
    """One EApteka selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class EaptekaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the EApteka connector."""

    connector: str = Field(default="eapteka", description="Connector name.")
    checks: dict[str, EaptekaSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
