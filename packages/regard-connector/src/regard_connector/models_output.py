"""Typed responses for the Regard (regard.ru) connector.

Every field carries a semantic description so an LLM agent can decide whether
the response answers the question without guessing at upstream field names.
Missing or unavailable prices are always ``None`` — never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Regard search, card, and selfcheck responses.
# SCOPE: Public wire schemas with shared marketplace discount wording and zero personal-data fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-REGARD; M-SOURCES; R-REGARD-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# RegardSpec: One grouped hardware specification row (group, label, value).
# RegardProduct: Normalized catalog offer returned by regard_search.
# RegardSearchResponse: Paginated search response envelope.
# RegardCardResponse: Detailed product card with MPN, specs, category path, and stock truth.
# RegardSelfcheckEntry/RegardSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Regard response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class RegardSpec(BaseModel):
    """One normalized technical specification row from a Regard product card."""

    group: str = Field(default="", description="Specification section heading (e.g. 'Основные', 'Память').")
    label: str = Field(default="", description="Specification property label (e.g. 'Socket', 'Количество ядер').")
    value: str = Field(default="", description="Normalized specification value with units when present.")


class RegardProduct(BaseModel):
    """One Regard catalog listing as returned by ``regard_search``."""

    product_id: str = Field(default="", description="Numeric Regard product id — pass to regard_card for full specs.")
    title: str = Field(default="", description="Full product title including category prefix when provided upstream.")
    brand: str = Field(default="", description="Manufacturer / brand name (upstream vendor field).")
    mpn: str = Field(
        default="",
        description="Manufacturer part number / code ('Код производителя', upstream vendorcode), when listed.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current ruble price displayed to every buyer for an in-stock item. "
            "None when out of stock (show_flag=0) or absent — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when on promotion — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    rating: float | None = Field(
        default=None,
        description="Average buyer rating on the 1..5 scale; None when unrated (0 reviews) or absent.",
    )
    review_count: int | None = Field(
        default=None,
        description="Number of buyer reviews reported upstream; 0 means zero reviews, None means absent.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when available (show_flag=1), False when out of stock (show_flag=0), None when unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream flags the listing as preorder.")
    is_markdown: bool = Field(
        default=False,
        description="True when upstream flags the listing as markdown / clearance (уценка).",
    )
    brief: str = Field(default="", description="Short hardware specification summary with HTML markup removed.")
    url: str = Field(default="", description="Canonical product page URL on https://www.regard.ru.")
    image: str = Field(default="", description="Primary product image URL on https://www.regard.ru.")


class RegardSearchResponse(BaseModel):
    """Paginated search result page from Regard's public catalog API."""

    query: str = Field(default="", description="Trimmed search query sent to Regard.")
    sort: str = Field(default="popularity", description="Sort order applied: popularity, price_asc, or price_desc.")
    page: int = Field(default=1, description="1-based page number of this result slice.")
    total_available: int | None = Field(
        default=None,
        description="Total matching listings upstream reports (recordsFiltered), when provided.",
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist beyond this slice.")
    returned: int = Field(default=0, description="Number of products in items.")
    items: list[RegardProduct] = Field(default_factory=list, description="Products on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class RegardCardResponse(BaseModel):
    """Full product detail from Regard's public product JSON endpoint."""

    product_id: str = Field(default="", description="Numeric Regard product id.")
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Manufacturer / brand name.")
    mpn: str = Field(default="", description="Primary manufacturer part number ('Код производителя').")
    alternative_mpns: list[str] = Field(
        default_factory=list,
        description="Alternative manufacturer part numbers reported upstream, when present.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current ruble price displayed on the product page for an in-stock item. "
            "None when out of stock (show_flag=0 / HTTP 410 archived card) or absent — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when on promotion — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    rating: float | None = Field(
        default=None,
        description="Average buyer rating on the 1..5 scale; None when unrated (0 reviews) or absent.",
    )
    review_count: int | None = Field(
        default=None,
        description="Number of buyer reviews reported upstream.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when available (show_flag=1), False when out of stock (show_flag=0), None when unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream flags the listing as preorder.")
    is_markdown: bool = Field(
        default=False, description="True when upstream flags the listing as markdown / clearance."
    )
    category_path: list[str] = Field(
        default_factory=list,
        description="Catalog breadcrumb titles from root category to leaf (e.g. ['Комплектующие для ПК', 'Процессоры']).",
    )
    brief: str = Field(default="", description="Short hardware specification summary with HTML markup removed.")
    description: str = Field(default="", description="Longer product description text when present (plain text).")
    specs: list[RegardSpec] = Field(
        default_factory=list,
        description="Grouped technical specifications extracted from characteristics/short_characteristics.",
    )
    badges: list[str] = Field(
        default_factory=list,
        description="Storefront badge texts (e.g. 'Хит продаж', 'Новинка', 'Акция').",
    )
    url: str = Field(default="", description="Canonical product page URL on https://www.regard.ru.")
    image: str = Field(default="", description="Primary product image URL on https://www.regard.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class RegardSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the Regard drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class RegardSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``regard_selfcheck``."""

    connector: str = Field(default="regard", description="Connector name.")
    checks: dict[str, RegardSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
