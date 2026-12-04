"""Typed output models for DOM Лента / ex-OBI (new.domlenta.ru)."""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for DOM Лента search, card, and selfcheck responses.
# SCOPE: Public wire schemas with explicit DIY unit pricing and zero personal-data fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-DOMLENTA; M-SOURCES; R-DOMLENTA-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics metadata with in-process TTL cache flag.
# DomlentaProduct: One normalized DIY catalog offer from offers:search.
# DomlentaSearchResponse: Paginated search response envelope.
# DomlentaCardResponse: Product card detail envelope.
# DomlentaSelfcheckEntry/DomlentaSelfcheckResponse: Tri-state drift canary models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one DOM Лента response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class DomlentaProduct(BaseModel):
    """One DOM Лента (ex-OBI) catalog listing returned by ``domlenta_search``."""

    product_id: str = Field(default="", description="Numeric DOM Лента product_id — pass to domlenta_card.")
    offer_id: str = Field(default="", description="Regional offer id reported upstream.")
    vendor_code: str = Field(default="", description="Store SKU / article code (external_id / vendor_code).")
    title: str = Field(default="", description="Product title as listed by DOM Лента.")
    brand: str = Field(default="", description="Manufacturer or brand name, when present.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current everyday ruble price per price_unit for an in-stock item. "
            "None when out of stock or absent — never 0."
        ),
    )
    price_unit: str = Field(
        default="",
        description="Selling unit for price_rub (e.g. 'шт.', 'уп.', 'м²', 'м.п.', 'л', 'кг').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when active — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description="Secondary informational ruble price in secondary_price_unit (e.g. per m² vs pack), when provided.",
    )
    secondary_price_unit: str = Field(
        default="",
        description="Unit for secondary_price_rub (e.g. 'м²', 'уп.'), empty when absent.",
    )
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional loyalty/club price when shown separately; never mixed into everyday price_rub.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when active with positive stock in the selected region, False when unavailable, None if unknown.",
    )
    stock_qty: int | None = Field(
        default=None,
        description="Total available units across regional stores (0 when out of stock, None when absent).",
    )
    stores_in_stock: int | None = Field(
        default=None,
        description="Count of regional stores currently reporting positive stock.",
    )
    category_path: list[str] = Field(
        default_factory=list,
        description="Catalog category breadcrumb names from root to leaf.",
    )
    url: str = Field(default="", description="Canonical DOM Лента product URL on https://new.domlenta.ru.")
    image: str = Field(default="", description="Primary product image URL on https://media.domlenta.ru.")


class DomlentaSearchResponse(BaseModel):
    """Paginated search result page from DOM Лента's public catalog API."""

    query: str = Field(default="", description="Trimmed search query sent to DOM Лента.")
    region_id: int = Field(default=1, description="Region id queried (1 = Moscow).")
    sort: str = Field(default="relevance", description="Sort applied: relevance, price_asc, popular, or name.")
    page: int = Field(default=1, description="1-based page number.")
    total_available: int | None = Field(default=None, description="Total matching offers reported in meta.pagination.")
    has_next_page: bool = Field(default=False, description="Whether more result pages exist.")
    returned: int = Field(default=0, description="Number of offers in items.")
    items: list[DomlentaProduct] = Field(default_factory=list, description="Offers on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class DomlentaCardResponse(BaseModel):
    """Full product offer detail from DOM Лента (ex-OBI)."""

    product_id: str = Field(default="", description="Numeric DOM Лента product_id.")
    offer_id: str = Field(default="", description="Regional offer id.")
    vendor_code: str = Field(default="", description="Store SKU / article code.")
    barcode: str = Field(default="", description="EAN/GTIN barcode when provided upstream.")
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Manufacturer or brand name.")
    price_rub: float | None = Field(
        default=None,
        description="Current everyday ruble price per price_unit. None when out of stock or absent — never 0.",
    )
    price_unit: str = Field(default="", description="Selling unit for price_rub (e.g. 'шт.', 'уп.', 'м²').")
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when active — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    secondary_price_rub: float | None = Field(
        default=None,
        description="Secondary informational ruble price in secondary_price_unit, when provided.",
    )
    secondary_price_unit: str = Field(default="", description="Unit for secondary_price_rub.")
    club_price_rub: float | None = Field(
        default=None,
        description="Conditional loyalty/club price kept strictly separate from everyday price_rub.",
    )
    in_stock: bool | None = Field(default=None, description="True when in stock in region, False when unavailable.")
    stock_qty: int | None = Field(default=None, description="Total available units across regional stores.")
    stores_in_stock: int | None = Field(default=None, description="Count of regional stores with stock.")
    weight_kg: float | None = Field(default=None, description="Gross weight in kilograms, when listed.")
    dimensions_mm: str = Field(default="", description="Length x Width x Height in mm, when listed.")
    category_path: list[str] = Field(default_factory=list, description="Catalog category breadcrumb names.")
    description: str = Field(default="", description="Plain-text product description with HTML stripped.")
    url: str = Field(default="", description="Canonical DOM Лента product URL on https://new.domlenta.ru.")
    image: str = Field(default="", description="Primary product image URL on https://media.domlenta.ru.")
    region_id: int = Field(default=1, description="Region id queried (1 = Moscow).")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class DomlentaSelfcheckEntry(SelfCheckEntryBase):
    """Per-family verdict for the DOM Лента drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class DomlentaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``domlenta_selfcheck``."""

    connector: str = Field(default="domlenta", description="Connector name.")
    checks: dict[str, DomlentaSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
