"""Pydantic output models for the Gold Apple (goldapple.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Gold Apple beauty search, product card and selfcheck outputs with loyalty-price separation and zero PII.
# SCOPE: Typed wire output models only; no personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-GOLDAPPLE; M-SOURCES; R-GOLDAPPLE-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# GoldappleSpecOut: One product specification pair.
# GoldappleVariantOut: One shade or volume SKU variant on a product card.
# GoldappleSearchItemOut: One search result item with separate everyday and loyalty-card prices.
# GoldappleSearchResponse: Search response envelope with _meta alias.
# GoldappleCardResponse: Product card response envelope with _meta alias.
# GoldappleSelfcheckCheckOut/GoldappleSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Gold Apple carries the shared validation envelope unchanged."""


class GoldappleSpecOut(BaseModel):
    label: str = Field(description="Product attribute label (e.g. 'тип продукта', 'объём').")
    value: str = Field(description="Product attribute value.")


class GoldappleVariantOut(BaseModel):
    item_id: str = Field(description="Variant SKU itemId (pass to goldapple_card to inspect that shade/volume).")
    shade_or_volume: str | None = Field(
        default=None,
        description="Shade name and/or volume (e.g. '05, Коричневый', '100 мл').",
    )
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles (without loyalty card); None when absent, OOS, or loyalty-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough everyday price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional Gold Apple loyalty-card price in rubles when lower than price_rub; never substituted for price_rub.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Verified everyday percentage discount ({MARKETPLACE_PRICE_WORDING}; "
            "never loyalty-only discount); None when absent or OOS."
        ),
    )
    in_stock: bool | None = Field(default=None, description="True when variant is in stock, False when OOS, else None.")
    url: str | None = Field(default=None, description="Canonical variant URL on https://goldapple.ru/.")


class GoldappleSearchItemOut(BaseModel):
    item_id: str | None = Field(default=None, description="Gold Apple numeric SKU itemId (pass to goldapple_card).")
    main_variant_item_id: str | None = Field(
        default=None, description="Default parent/main variant itemId when present."
    )
    brand: str | None = Field(default=None, description="Brand name (e.g. 'VIVIENNE SABO', 'DIOR').")
    product_line: str | None = Field(default=None, description="Product line or shade label.")
    product_type: str | None = Field(default=None, description="Product category/type descriptor.")
    title: str | None = Field(default=None, description="Composed human-readable display title (brand + name + type).")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles (without loyalty card); None when absent, OOS, or loyalty-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough everyday price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Gold Apple loyalty-card price in rubles when lower than everyday price_rub; "
            "never substituted for price_rub — None when absent."
        ),
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Verified everyday percentage discount from price_rub vs old_price_rub ({MARKETPLACE_PRICE_WORDING}); "
            "None when absent, OOS, or loyalty-only."
        ),
    )
    price_from: bool | None = Field(
        default=None,
        description="True when upstream indicates a multi-variant starting price ('от X ₽').",
    )
    promo_note: str | None = Field(
        default=None,
        description="Optional promo-code badge text (informational only; never subtracted from price_rub).",
    )
    volume_or_shade: str | None = Field(default=None, description="Selected volume or shade summary when present.")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale; None when unrated."
    )
    review_count: int | None = Field(default=None, description="Number of customer reviews/ratings; None when absent.")
    in_stock: bool | None = Field(
        default=None, description="True when available for purchase, False when OOS, else None."
    )
    url: str | None = Field(default=None, description="Canonical product URL on https://goldapple.ru/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on Gold Apple CDN.")


class GoldappleSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned.")
    items: list[GoldappleSearchItemOut] = Field(default_factory=list, description="Matching beauty catalog items.")
    suggestions: list[str] = Field(default_factory=list, description="Related search suggestions returned upstream.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class GoldappleCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    item_id: str | None = Field(default=None, description="Verified Gold Apple numeric SKU itemId.")
    main_variant_item_id: str | None = Field(default=None, description="Main variant itemId for configurable products.")
    brand: str | None = Field(default=None, description="Brand name.")
    product_line: str | None = Field(default=None, description="Product line designation.")
    product_type: str | None = Field(default=None, description="Product type descriptor.")
    title: str | None = Field(default=None, description="Composed product title (brand + name + type).")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles (without loyalty card); None when absent, OOS, or loyalty-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Strikethrough everyday price in rubles — {MARKETPLACE_PRICE_WORDING}.",
    )
    card_price_rub: float | None = Field(
        default=None,
        description="Conditional Gold Apple loyalty-card price in rubles; never substituted for price_rub.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=(
            f"Verified everyday percentage discount ({MARKETPLACE_PRICE_WORDING}); "
            "None when absent, OOS, or loyalty-only."
        ),
    )
    volume_or_shade: str | None = Field(default=None, description="Selected shade and/or volume of this itemId.")
    in_stock: bool | None = Field(default=None, description="True when sellable now, False when OOS, else None.")
    is_adult: bool | None = Field(default=None, description="Upstream adult-content flag when declared.")
    category_path: str | None = Field(default=None, description="Breadcrumb category hierarchy.")
    description: str | None = Field(default=None, description="Plain-text product description (HTML stripped).")
    specs: list[GoldappleSpecOut] = Field(
        default_factory=list, description="Product attributes from productDescription."
    )
    variants: list[GoldappleVariantOut] = Field(
        default_factory=list,
        description="Available shade/volume variants for this product.",
    )
    url: str = Field(default="", description="Canonical product URL on https://goldapple.ru/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on Gold Apple CDN.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class GoldappleSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class GoldappleSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, GoldappleSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
