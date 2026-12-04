"""Pydantic output models for the OnlineTrade.ru MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe OnlineTrade outputs with nullable prices, separate conditional club prices and qualified old prices.
# SCOPE: Typed wire output models only; no PII/personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-ONLINETRADE; M-SOURCES; R-ONLINETRADE-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# OnlinetradeSearchItemOut: One rendered search tile with everyday/old/club price separation.
# OnlinetradeSearchResponse: Search response envelope with _meta alias.
# OnlinetradeCardResponse: Product card response envelope with _meta alias.
# OnlinetradeSelfcheckCheckOut/OnlinetradeSelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """OnlineTrade carries the shared envelope unchanged."""


class OnlinetradeSearchItemOut(BaseModel):
    product_id: str | None = Field(default=None, description="OnlineTrade numeric product code (Код товара).")
    title: str | None = Field(default=None, description="Product title as displayed on the tile.")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles; None when absent or club-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    club_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional ON-club member price in rubles when shown separately; "
            "never substituted for price_rub — None when absent."
        ),
    )
    mpn: str | None = Field(
        default=None, description="Manufacturer part number (Код производителя) when printed on the tile."
    )
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale; None when unrated."
    )
    review_count: int | None = Field(
        default=None, description="Number of ratings/reviews linked from the tile; None when absent."
    )
    is_available: bool | None = Field(
        default=None,
        description="True when the tile shows an active Buy button (Купить), False when out of stock, else None.",
    )
    url: str | None = Field(default=None, description="Canonical product URL on www.onlinetrade.ru.")
    image_url: str | None = Field(default=None, description="Product thumbnail URL on static.onlinetrade.ru.")


class OnlinetradeSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    tier_used: str | None = Field(default=None, description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned.")
    items: list[OnlinetradeSearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class OnlinetradeCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str | None = Field(default=None, description="OnlineTrade numeric product code (Код товара).")
    title: str | None = Field(default=None, description="Product title from the card heading.")
    price_rub: float | None = Field(
        default=None,
        description="Regular everyday price in rubles; None when absent or club-only — never 0.",
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    club_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional ON-club member price in rubles when shown separately; "
            "never substituted for price_rub — None when absent."
        ),
    )
    mpn: str | None = Field(default=None, description="Manufacturer part number (Код производителя / schema.org sku).")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale from schema.org metadata."
    )
    review_count: int | None = Field(
        default=None, description="Total number of star ratings (schema.org ratingCount); None when absent."
    )
    is_available: bool | None = Field(default=None, description="Whether the product is sellable now.")
    url: str = Field(default="", description="Canonical product URL on www.onlinetrade.ru.")
    tier_used: str = Field(default="", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class OnlinetradeSelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class OnlinetradeSelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, OnlinetradeSelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
