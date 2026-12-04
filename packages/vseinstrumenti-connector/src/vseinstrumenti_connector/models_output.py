"""Pydantic output models for the VseInstrumenti.ru MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe VseInstrumenti.ru search, card and selfcheck outputs with nullable prices and zero PII.
# SCOPE: Typed wire output models only; no personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-VSEINSTRUMENTI; M-SOURCES; R-VSEINSTRUMENTI-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# VseinstrumentiSpecOut: One normalized product specification pair.
# VseinstrumentiSearchItemOut: One rendered search tile with separate product_id and sku_code.
# VseinstrumentiSearchResponse: Search response envelope with _meta alias.
# VseinstrumentiCardResponse: Product card response envelope with _meta alias.
# VseinstrumentiSelfcheckCheckOut/VseinstrumentiSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """VseInstrumenti carries the shared validation envelope unchanged."""


class VseinstrumentiSpecOut(BaseModel):
    label: str = Field(description="Specification attribute label.")
    value: str = Field(description="Specification attribute value.")


class VseinstrumentiSearchItemOut(BaseModel):
    product_id: str | None = Field(
        default=None,
        description="VseInstrumenti URL offer ID (trailing digits in /product/<slug>-<id>/; pass to vseinstrumenti_card).",
    )
    sku_code: str | None = Field(
        default=None,
        description="Store display code (Код товара) shown on the tile; may differ from product_id.",
    )
    title: str | None = Field(default=None, description="Product title as displayed on the tile.")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles; None when absent or out of stock — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Verified percentage discount computed strictly from everyday price_rub vs old_price_rub "
            f"({MARKETPLACE_PRICE_WORDING}); None when absent or OOS."
        ),
    )
    rating: float | None = Field(
        default=None,
        description="Aggregate star rating on the 0..5 scale; None when unrated.",
    )
    review_count: int | None = Field(
        default=None,
        description="Number of customer ratings/reviews shown on the tile; None when absent.",
    )
    is_available: bool | None = Field(
        default=None,
        description="True when available to buy or pick up, False when out of stock ('Нет в наличии'), else None.",
    )
    availability_text: str | None = Field(
        default=None,
        description="Displayed store/warehouse stock summary text when present.",
    )
    url: str | None = Field(default=None, description="Canonical product URL on www.vseinstrumenti.ru.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL on cdn.vseinstrumenti.ru.")


class VseinstrumentiSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned.")
    items: list[VseinstrumentiSearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class VseinstrumentiCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(
        default=None,
        description="Verified VseInstrumenti URL offer ID matching the requested product.",
    )
    sku_code: str | None = Field(default=None, description="Displayed Код товара on the card.")
    title: str | None = Field(default=None, description="Product title from the card heading.")
    brand: str | None = Field(default=None, description="Brand name from schema.org/Product metadata.")
    model: str | None = Field(default=None, description="Manufacturer model identifier when present.")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles; None when absent or out of stock — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Verified percentage discount computed strictly from everyday price_rub vs old_price_rub "
            f"({MARKETPLACE_PRICE_WORDING}); None when absent or OOS."
        ),
    )
    rating: float | None = Field(
        default=None,
        description="Aggregate star rating on the 0..5 scale; None when unrated.",
    )
    review_count: int | None = Field(
        default=None,
        description="Total number of star ratings/reviews; None when absent.",
    )
    is_available: bool | None = Field(
        default=None,
        description="True when sellable/in stock, False when out of stock, else None.",
    )
    availability_text: str | None = Field(
        default=None,
        description="Store and warehouse availability summary.",
    )
    description: str | None = Field(default=None, description="Trimmed product description text.")
    specs: list[VseinstrumentiSpecOut] = Field(
        default_factory=list,
        description="Key technical specifications from schema.org additionalProperty.",
    )
    url: str = Field(default="", description="Canonical product URL on www.vseinstrumenti.ru.")
    image_url: str | None = Field(default=None, description="Primary product image URL on cdn.vseinstrumenti.ru.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class VseinstrumentiSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class VseinstrumentiSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, VseinstrumentiSelfcheckCheckOut] = Field(
        default_factory=dict, description="Per-subcheck results."
    )


# END_BLOCK_OUTPUT_MODELS
