"""Typed output models for the NIX (nix.ru) connector.

NIX publishes up to three distinct price tiers (verified live 2026-12-03):
  - ``price_rub``: everyday Moscow retail price («ЦЕНА», ``meta_price``, or the
    ``до`` column of FastSearch when two prices appear; single-column rows put
    this same everyday price in the left column). None when absent, never 0.
  - ``superprice_rub``: conditional prepayment/branch «СУПЕРЦЕНА» (requires
    online card or bank prepayment for pickup at selected branches). Never
    promoted to ``price_rub`` or ranked in price comparison.
  - ``corporate_price_rub``: non-cash legal-entity price («за б/н юрлицам»)
    shown on product cards.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, metadata, and tri-state selfcheck responses for NIX.
# SCOPE: Public Pydantic output schemas with strict price-tier separation and zero personal fields.
# DEPENDS: mcp_core.models; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-NIX; M-MODELS; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# NixProduct: One FastSearch listing row with everyday retail and optional superprice.
# NixSearchResponse: Paginated FastSearch response with totals and validation metadata.
# NixCardResponse: Full product card detail with retail/superprice/corporate tiers and hardware specs.
# NixSelfcheckEntry/NixSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for NIX."""

    extraction: str = Field(
        default="",
        description="Extraction source: 'fast_search' (FastSearch/goods JSON+HTML) or 'card_html' (cp1251 card page).",
    )


class NixProduct(BaseModel):
    """One NIX FastSearch listing row."""

    good_id: str = Field(
        default="", description="Numeric NIX product id — pass to nix_card for full specs and b/n price."
    )
    title: str = Field(default="", description="Full NIX catalog title, including OEM/BOX/RTL packaging and key specs.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday Moscow retail price in roubles («ЦЕНА»). None when absent or unparseable — never 0. "
            "Never carries the conditional prepayment superprice."
        ),
    )
    superprice_rub: float | None = Field(
        default=None,
        description=(
            "Conditional prepayment/branch «СУПЕРЦЕНА» in roubles when strictly lower than price_rub. "
            "Requires online prepayment for specific branch pickup — not the everyday price."
        ),
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when orderable in the selected NIX store scope (CanBeSold), False when unavailable, None if unknown.",
    )
    in_stock_now: bool | None = Field(
        default=None,
        description="True when NIX shows immediate shelf stock ('ЕСТЬ'), False for dated warehouse supply (e.g. '08.12') or unavailable.",
    )
    availability: str = Field(
        default="",
        description="Raw NIX availability badge ('ЕСТЬ' for immediate stock, or supply date like '08.12').",
    )
    url: str = Field(default="", description="Canonical product card URL on https://www.nix.ru.")


class NixSearchResponse(BaseModel):
    """Paginated search result from NIX FastSearch."""

    query: str = Field(default="", description="Search query sent to NIX FastSearch.")
    page: int = Field(default=1, description="1-based page number.")
    page_count: int | None = Field(default=None, description="Total result pages reported by NIX pagination.")
    total_available: int | None = Field(default=None, description="Total matching items reported by NIX.")
    has_next_page: bool = Field(default=False, description="Whether another result page exists.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    store: str = Field(default="", description="NIX store scope queried (default Moscow 'msk-0_1721_1').")
    items: list[NixProduct] = Field(default_factory=list, description="Matching products in NIX display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class NixCardResponse(BaseModel):
    """Full product card detail from a NIX cp1251 product page."""

    good_id: str = Field(default="", description="Numeric NIX product id.")
    title: str = Field(default="", description="Full product title from the card heading.")
    brand: str = Field(default="", description="Manufacturer brand from schema.org metadata.")
    sku: str = Field(default="", description="Manufacturer part number / SKU (e.g. 'CM8071504821015').")
    spec_summary: str = Field(default="", description="Concise checkmark specification summary beneath the heading.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday Moscow retail price in roubles («ЦЕНА» / schema.org price). "
            "None when absent or unparseable — never 0."
        ),
    )
    superprice_rub: float | None = Field(
        default=None,
        description=(
            "Conditional prepayment/branch «СУПЕРЦЕНА» in roubles when shown below price_rub. Not the everyday price."
        ),
    )
    corporate_price_rub: float | None = Field(
        default=None,
        description="Non-cash legal-entity price in roubles («за б/н юрлицам») when shown on the card.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True for schema.org/InStock (orderable), False for OutOfStock/SoldOut, None if unknown.",
    )
    availability: str = Field(default="", description="Normalized availability label ('InStock', 'OutOfStock', etc.).")
    specs: dict[str, str] = Field(
        default_factory=dict,
        description="Structured hardware specifications from #PriceTable (bounded to key rows).",
    )
    url: str = Field(default="", description="Canonical product card URL on https://www.nix.ru.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class NixSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for NIX selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class NixSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for NIX."""

    connector: str = Field(default="nix", description="Connector name.")
    checks: dict[str, NixSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
