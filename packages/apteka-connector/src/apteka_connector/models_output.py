"""Typed Pydantic output models for the Apteka.ru online pharmacy connector (Tier-2 CDP).

Price-role honesty:
  - On search tiles that group multiple dosages/pack counts (showing ``от X ₽``),
    ``min_price_rub`` carries the minimum, ``is_from_price=True``, and
    ``price_rub=None`` so a multi-variant range is never disguised as a single
    pack price. Single-pack search tiles and product cards populate concrete
    ``price_rub`` matched strictly to the requested SKU.
  - Missing, zero, or out-of-stock prices stay ``None`` — never ``0``.
  - Catalog facts only — zero medical advice or dosing guidance.
  - Reviewer personal names are omitted at parse time (R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Apteka.ru search, card, anonymized review and selfcheck schemas.
# SCOPE: Variant-range vs concrete SKU price separation; dosage/pack/MNN facts; zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/ConfigDict/Field.
# LINKS: M-APTEKA-MODELS; M-APTEKA; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# AptekaSearchItemOut: One Apteka.ru search tile with variant-group 'from' vs concrete price separation.
# AptekaSearchResponse: Search result list from Apteka.ru rendered DOM.
# AptekaReviewOut: One anonymized buyer review (author omitted per R-NO-PERSONAL-DATA).
# AptekaCardResponse: Full SKU-matched product card catalog facts and anonymized reviews.
# AptekaSelfcheckEntry / AptekaSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Apteka.ru carries the shared provenance envelope unchanged."""


class AptekaSearchItemOut(BaseModel):
    product_id: str = Field(
        default="", description="24-character hex Apteka.ru SKU id (pass to apteka_card for exact pack price)."
    )
    slug: str = Field(default="", description="Product path segment under /product/<slug>/.")
    title: str = Field(default="", description="Product display title shown on the search tile.")
    brand: str | None = Field(default=None, description="Brand/manufacturer label shown on the search tile.")
    variants: list[str] = Field(
        default_factory=list,
        description="Variant labels shown on the tile (e.g. ['200 мг', '400 мг'] or pack counts).",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Concrete single-pack price in RUB when no 'от' prefix is shown. "
            "None on multi-variant 'от X ₽' tiles (call apteka_card for the exact SKU price) or when missing — never 0."
        ),
    )
    min_price_rub: float | None = Field(
        default=None,
        description="Displayed tile minimum price in RUB ('от X ₽' on multi-variant tiles, or concrete price). Never 0.",
    )
    is_from_price: bool = Field(
        default=False,
        description="True when Apteka.ru displays 'от' before the tile price across multiple dosages or pack sizes.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount badge percentage — {MARKETPLACE_PRICE_WORDING}.",
    )
    rating: float | None = Field(
        default=None, description="Average buyer star rating on a 0..5 scale; None when unrated."
    )
    url: str | None = Field(default=None, description="Canonical https://apteka.ru/product/<slug>/ URL.")
    image_url: str | None = Field(default=None, description="Primary product thumbnail URL.")


class AptekaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Apteka.ru.")
    total: int | None = Field(default=None, description="Total matching catalog products reported on the page.")
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[AptekaSearchItemOut] = Field(
        default_factory=list, description="Matching Apteka.ru pharmacy catalog tiles."
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class AptekaReviewOut(BaseModel):
    rating: float | None = Field(default=None, description="Review star rating on a 0..5 scale.")
    date: str | None = Field(default=None, description="Review publication date when provided.")
    text: str | None = Field(default=None, description="Review text (personal author name omitted).")


class AptekaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(default="", description="24-character hex Apteka.ru SKU id.")
    title: str = Field(
        default="", description="Full SKU title preserving dosage, release form and pack count verbatim."
    )
    dosage: str | None = Field(default=None, description="Stated dosage strength (e.g. '400 мг').")
    release_form: str | None = Field(default=None, description="Stated release form (e.g. 'капсулы').")
    pack_count: int | None = Field(default=None, description="Numeric unit count per pack (e.g. 20).")
    active_substance: str | None = Field(default=None, description="Active substance (МНН / INN) from card metadata.")
    brand: str | None = Field(default=None, description="Brand label from card metadata.")
    manufacturer: str | None = Field(default=None, description="Manufacturer label from the product attributes.")
    country: str | None = Field(default=None, description="Country of origin code when reported.")
    price_rub: float | None = Field(
        default=None,
        description="Concrete SKU price in RUB matched to this exact pack/dosage. Missing or OOS is None — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None, description="True when SKU is InStock/available, False when OutOfStock, else None."
    )
    rating: float | None = Field(default=None, description="Product star rating on a 0..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Buyer review count when reported.")
    url: str | None = Field(default=None, description="Canonical https://apteka.ru/product/.../ URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL.")
    reviews: list[AptekaReviewOut] = Field(
        default_factory=list,
        description="Anonymized buyer reviews sample (personal author names omitted per R-NO-PERSONAL-DATA).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class AptekaSelfcheckEntry(SelfCheckEntryBase):
    """One Apteka.ru selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class AptekaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Apteka.ru connector."""

    connector: str = Field(default="apteka", description="Connector name.")
    checks: dict[str, AptekaSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
