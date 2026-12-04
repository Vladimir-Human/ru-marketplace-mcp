"""Typed output models for the KNS (kns.ru) connector.

Prices keep three roles strictly separate:
  - ``price_rub``: everyday retail price (includes VAT as shown on KNS); None when absent, never 0.
  - ``club_price_rub``: conditional "Клубная цена" (KNS club member discount), never ranked as everyday.
  - ``old_price_rub``: struck-through reference price, qualified with ``MARKETPLACE_PRICE_WORDING``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for KNS.
# SCOPE: Public Pydantic output schemas with strict price-role separation and zero personal fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-KNS; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# KnsProduct: One search or catalog listing row with separate everyday, club, and struck prices.
# KnsSearchResponse: Paginated search response with match totals and validation metadata.
# KnsCardResponse: Full product card detail including VAT note, pickup/delivery, and ratings.
# KnsSelfcheckEntry/KnsSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for KNS pages."""

    extraction: str = Field(
        default="",
        description=(
            "How the answer was obtained: 'search_html' (/search.aspx listing), "
            "'catalog_redirect' (301 to /catalog/... filter page), or 'card_html' (product page)."
        ),
    )


class KnsProduct(BaseModel):
    """One KNS catalog or search listing row."""

    product_id: str = Field(default="", description="Numeric KNS catalog code (Код товара).")
    slug: str = Field(default="", description="URL slug under /product/<slug>/ — pass to kns_card for full detail.")
    title: str = Field(default="", description="Product title, including OEM/BOX packaging suffix when stated.")
    spec_summary: str = Field(default="", description="Short hardware specification summary shown on the listing row.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday retail price in roubles (includes VAT as displayed by KNS). "
            "None when absent or unparseable — never 0. Never carries club_price_rub or old_price_rub."
        ),
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional KNS club price («Клубная цена») in roubles when shown. Not the everyday price.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles, {MARKETPLACE_PRICE_WORDING}. Never quote as the price.",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when KNS marks the item in stock («в наличии»), False when backorder/sold out, None if unknown.",
    )
    availability: str = Field(
        default="",
        description="Raw stock label shown on the listing (e.g. 'в наличии', 'под заказ', 'Ожидается').",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when shown.")
    review_count: int | None = Field(default=None, description="Number of buyer reviews shown on the listing.")
    url: str = Field(default="", description="Canonical product page URL on https://www.kns.ru.")
    image: str = Field(default="", description="Primary product thumbnail URL.")


class KnsSearchResponse(BaseModel):
    """Paginated search result from KNS."""

    query: str = Field(default="", description="Search query as sent to KNS.")
    page: int = Field(default=1, description="1-based page number.")
    page_count: int | None = Field(default=None, description="Total result pages reported by pagination.")
    total_available: int | None = Field(default=None, description="Total matching products reported by KNS.")
    has_next_page: bool = Field(default=False, description="Whether a subsequent page exists.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    resolved_url: str = Field(
        default="",
        description="Final KNS URL after following any single same-host canonical redirect.",
    )
    items: list[KnsProduct] = Field(default_factory=list, description="Matching products in KNS display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class KnsCardResponse(BaseModel):
    """Full product card detail from a KNS product page."""

    product_id: str = Field(default="", description="Numeric KNS catalog code (Код товара / schema.org sku).")
    slug: str = Field(default="", description="Product URL slug under /product/<slug>/.")
    title: str = Field(default="", description="Product title from the card heading.")
    brand: str = Field(default="", description="Manufacturer brand from schema.org metadata.")
    spec_summary: str = Field(default="", description="Concise hardware specification line from schema.org metadata.")
    description: str = Field(default="", description="Bounded product description text from the card.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday retail price in roubles (includes VAT as shown on KNS). "
            "None when absent or unparseable — never 0."
        ),
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional KNS club price («Клубная цена») in roubles when shown. Not the everyday price.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price in roubles, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    vat_note: str = Field(default="", description="VAT disclosure line shown on the card (e.g. 'Включая НДС 22%').")
    in_stock: bool | None = Field(
        default=None,
        description="True for schema.org/InStock, False for SoldOut/OutOfStock/backorder, None if unknown.",
    )
    availability: str = Field(default="", description="Displayed availability text on the card.")
    pickup_info: str = Field(default="", description="Displayed Moscow pickup timing/cost note when present.")
    delivery_info: str = Field(default="", description="Displayed delivery timing/cost note when present.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale.")
    review_count: int | None = Field(
        default=None, description="Number of ratings/reviews reported in schema.org metadata."
    )
    url: str = Field(default="", description="Canonical product page URL on https://www.kns.ru.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class KnsSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for KNS selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class KnsSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for KNS."""

    connector: str = Field(default="kns", description="Connector name.")
    checks: dict[str, KnsSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
