"""Pydantic output models for the Dixy (dixy.ru) MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Describe Dixy grocery outputs with nullable prices, separate Klub Druzey Dixy card prices, and weighted units.
# SCOPE: Typed wire output models only; no PII/personal-data field names and no I/O.
# DEPENDS: mcp_core.models, mcp_core.sources; Pydantic.
# LINKS: M-DIXY; M-SOURCES; R-DIXY-CONNECTOR; R-MARKETPLACE-PRICE-WORDING; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared validation metadata envelope.
# DixySearchItemOut: One listing card with everyday, old, Klub Druzey card and weighted unit fields separated.
# DixySearchResponse: Search response envelope with _meta alias.
# DixyCardResponse: Product card response envelope with _meta alias.
# DixySelfcheckCheckOut/DixySelfcheckResponse: Tri-state CLI canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Dixy carries the shared envelope unchanged."""


class DixySearchItemOut(BaseModel):
    product_id: str = Field(
        description="Dixy canonical product URL slug (pass directly to dixy_card, e.g. 'banany-spelye-10e0074360')."
    )
    xml_id: str | None = Field(default=None, description="Dixy catalog SKU / xml_id (may be alphanumeric/Cyrillic).")
    catalog_id: str | None = Field(default=None, description="Dixy internal numeric catalog element id.")
    title: str | None = Field(default=None, description="Product title as listed on dixy.ru.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday public price in rubles (for KDD card-promo items this is the non-card everyday price, "
            "never the card-discounted price); None when out of stock, hidden, or card-only — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough everyday price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Computed everyday percentage discount when old_price_rub > price_rub; None on OOS/KDD ({MARKETPLACE_PRICE_WORDING}).",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Klub Druzey Dixy (Клуб Друзей Дикси, status='kdd') loyalty-card price in rubles; "
            "strictly separate from everyday price_rub and unit_price_rub — None when absent."
        ),
    )
    promo_condition: str | None = Field(
        default=None, description="Displayed loyalty/promo badge qualifier (e.g. '-15% по карте')."
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Everyday per-kilogram price in rubles for loose weighted goods (symbol='кг'); None for packaged items.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Reference unit for unit_price_rub ('кг' for weighted goods, else None)."
    )
    unit: str | None = Field(default=None, description="Selling unit symbol ('шт' or 'кг').")
    is_weighted: bool | None = Field(
        default=None, description="True for weighted produce/goods (variant='весовой' or symbol='кг'), else False."
    )
    weight_text: str | None = Field(
        default=None, description="Gross/pack weight label reported by Dixy (e.g. '233 гр')."
    )
    weight_g: int | None = Field(default=None, description="Parsed weight in grams from weight_text when unambiguous.")
    min_order_quantum: float | None = Field(
        default=None,
        description="Ordering weight step for weighted goods (e.g. 0.7 kg for bananas, 3.0 kg for potatoes).",
    )
    is_available: bool | None = Field(
        default=None, description="True when canBuy is True with positive stock, False when unavailable/OOS."
    )
    brand: str | None = Field(default=None, description="Brand display name when present.")
    section: str | None = Field(default=None, description="Catalog section name (e.g. 'Молоко', 'Фрукты').")
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale; None when unrated."
    )
    url: str | None = Field(default=None, description="Canonical product URL on https://dixy.ru/product/<slug>/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on https://dixy.ru.")


class DixySearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query text.")
    page: int = Field(default=1, description="1-based page number requested.")
    total_results: int | None = Field(default=None, description="Total matching products reported by Dixy.")
    total_pages: int | None = Field(default=None, description="Total result pages reported by Dixy.")
    tier_used: str = Field(default="cdp", description="Fetch tier used (cdp or cache).")
    count: int = Field(default=0, description="Number of items returned on this page.")
    items: list[DixySearchItemOut] = Field(default_factory=list, description="Search result items.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class DixyCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(description="Dixy canonical product URL slug.")
    xml_id: str | None = Field(default=None, description="Dixy catalog SKU / xml_id.")
    catalog_id: str | None = Field(default=None, description="Dixy internal numeric catalog element id.")
    title: str | None = Field(default=None, description="Product title from the card.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday public price in rubles (non-card price for KDD items); "
            "None when out of stock, hidden, or card-only — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None, description=f"Strikethrough everyday price in rubles — {MARKETPLACE_PRICE_WORDING}."
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Computed everyday percentage discount when old_price_rub > price_rub; None on OOS/KDD ({MARKETPLACE_PRICE_WORDING}).",
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional Klub Druzey Dixy (Клуб Друзей Дикси) loyalty-card price in rubles; "
            "never substituted for price_rub or unit_price_rub — None when absent."
        ),
    )
    promo_condition: str | None = Field(
        default=None, description="Displayed loyalty/promo badge qualifier (e.g. '-15% по карте')."
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Everyday per-kilogram price in rubles for loose weighted goods; None for packaged items.",
    )
    unit_price_unit: str | None = Field(
        default=None, description="Reference unit for unit_price_rub ('кг' for weighted goods, else None)."
    )
    unit: str | None = Field(default=None, description="Selling unit symbol ('шт' or 'кг').")
    is_weighted: bool | None = Field(default=None, description="True for weighted goods, False for packaged items.")
    weight_text: str | None = Field(default=None, description="Gross/pack weight label reported by Dixy.")
    weight_g: int | None = Field(default=None, description="Parsed weight in grams when unambiguous.")
    min_order_quantum: float | None = Field(
        default=None, description="Ordering step for weighted goods (e.g. 0.7 kg for bananas)."
    )
    is_available: bool | None = Field(default=None, description="Whether the item is currently buyable.")
    stock_text: str | None = Field(
        default=None, description="Stock availability summary (e.g. 'В наличии достаточно')."
    )
    brand: str | None = Field(default=None, description="Brand display name.")
    section: str | None = Field(default=None, description="Catalog section name.")
    description: str | None = Field(
        default=None, description="Product description from LD+JSON (untrusted catalog prose)."
    )
    rating: float | None = Field(
        default=None, description="Aggregate star rating on the 0..5 scale; None when unrated."
    )
    url: str = Field(default="", description="Canonical product URL on https://dixy.ru/product/<slug>/.")
    image_url: str | None = Field(default=None, description="Primary product image URL on https://dixy.ru.")
    tier_used: str = Field(default="cdp", description="Fetch tier used (cdp or cache).")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class DixySelfcheckCheckOut(SelfCheckEntryBase):
    ok: bool | None = Field(default=None, description="Boolean health summary if applicable.")
    baseline: str = Field(default="", description="Baseline identifier used for comparison.")
    reason: str | None = Field(default=None, description="Reason code for non-healthy verdicts.")


class DixySelfcheckResponse(SelfCheckResponseBase):
    healthy: bool | None = Field(default=None, description="Whether all checks are healthy.")
    checks: dict[str, DixySelfcheckCheckOut] = Field(default_factory=dict, description="Per-subcheck results.")


# END_BLOCK_OUTPUT_MODELS
