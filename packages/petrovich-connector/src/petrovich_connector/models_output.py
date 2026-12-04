"""Typed responses for the Petrovich (petrovich.ru) connector.

Every field carries a semantic description so an LLM agent keeps regular
single-unit retail prices strictly apart from conditional «Карта Петрович»
club prices (``card_price_rub``), struck-through promo prices
(``old_price_rub``), and alternate unit prices (e.g. per m2 vs per pack).
Missing or unavailable prices are always ``None`` — never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Petrovich search, card, and selfcheck responses.
# SCOPE: Public wire schemas with shared marketplace discount wording, club-price/unit separation, and zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-PETROVICH; M-SOURCES; R-PETROVICH-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# PetrovichSpec: One normalized DIY/material specification row (label, value).
# PetrovichProduct: Normalized catalog item returned by petrovich_search.
# PetrovichSearchResponse: Paginated search response envelope.
# PetrovichCardResponse: Detailed product card with brand, MPN, specs, club/unit prices, and stock.
# PetrovichSelfcheckEntry/PetrovichSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Petrovich response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class PetrovichSpec(BaseModel):
    """One normalized technical specification row from a Petrovich product card."""

    label: str = Field(
        default="", description="Specification label (e.g. 'Бренд', 'Артикул', 'Напряжение аккумулятора')."
    )
    value: str = Field(default="", description="Normalized specification value with units when provided upstream.")


class PetrovichProduct(BaseModel):
    """One Petrovich DIY/building-materials listing as returned by ``petrovich_search``."""

    product_id: str = Field(
        default="", description="Numeric Petrovich product code (Код) — pass to petrovich_card for full specs."
    )
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Brand extracted from upstream properties ('Бренд'), when listed.")
    mpn: str = Field(
        default="",
        description="Manufacturer article / model code extracted from upstream properties ('Артикул'/'Модель'), when listed.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular single-unit retail ruble price (price.retail) for an available item. "
            "Never substitutes conditional 'Карта Петрович' club price; None when unavailable or absent — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'Карта Петрович' / Клуб Друзей club price (price.gold) when strictly below price_rub "
            "or when regular price_rub is absent; never replaces price_rub."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount retail ruble price (previous_price_retail) — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Retail discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    unit: str = Field(default="", description="Primary sellable unit for price_rub (e.g. 'шт', 'упак', 'л.').")
    alt_unit: str = Field(
        default="",
        description="Secondary reference unit when upstream quotes dual units (e.g. 'м2' alongside 'упак').",
    )
    alt_unit_price_rub: float | None = Field(
        default=None,
        description="Regular retail price per alt_unit (price_alt.retail) when dual units are active.",
    )
    alt_unit_card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'Карта Петрович' price per alt_unit (price_alt.gold) when strictly below "
            "alt_unit_price_rub or when alt_unit_price_rub is absent."
        ),
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when actively purchasable (is_can_buy and is_active), False when unavailable, None if unknown.",
    )
    supply_on_order: bool = Field(
        default=False,
        description="True when purchasable (in_stock=True) via supply/sales floor rather than main warehouse (is_not_in_stock=True).",
    )
    supply_days: int | None = Field(
        default=None,
        description="Estimated supply lead time in days when reported positively upstream.",
    )
    rating: float | None = Field(
        default=None,
        description="Average buyer rating on the 1..5 scale; None when unrated (0 reviews) or absent.",
    )
    review_count: int | None = Field(
        default=None,
        description="Number of buyer reviews reported upstream; 0 means zero reviews, None means absent.",
    )
    url: str = Field(default="", description="Canonical product page URL on https://moscow.petrovich.ru.")
    image: str = Field(default="", description="Primary product image URL on https://cs.p-static.ru.")


class PetrovichSearchResponse(BaseModel):
    """Paginated search result page from Petrovich's v5 catalog search API."""

    query: str = Field(default="", description="Trimmed search query sent to Petrovich.")
    sort: str = Field(default="relevance", description="Sort order applied: relevance, price_asc, or price_desc.")
    page: int = Field(default=1, description="1-based page number of this result slice.")
    total_available: int | None = Field(
        default=None,
        description="Total matching items upstream reports in pagination.total, when provided.",
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist beyond this slice.")
    returned: int = Field(default=0, description="Number of products in items.")
    items: list[PetrovichProduct] = Field(default_factory=list, description="Products on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class PetrovichCardResponse(BaseModel):
    """Full product detail from Petrovich's v5 product JSON endpoint."""

    product_id: str = Field(default="", description="Numeric Petrovich product code (Код).")
    title: str = Field(default="", description="Full product title.")
    brand: str = Field(default="", description="Brand extracted from upstream properties ('Бренд'), when listed.")
    mpn: str = Field(
        default="",
        description="Manufacturer article / model code extracted from upstream properties ('Артикул'/'Модель'), when listed.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular single-unit retail ruble price (price.retail) for an available item. "
            "Never substitutes conditional 'Карта Петрович' club price; None when unavailable or absent — never 0."
        ),
    )
    card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'Карта Петрович' / Клуб Друзей club price (price.gold) when strictly below price_rub "
            "or when regular price_rub is absent; never replaces price_rub."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount retail ruble price (previous_price_retail) — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Retail discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    unit: str = Field(default="", description="Primary sellable unit for price_rub (e.g. 'шт', 'упак', 'л.').")
    alt_unit: str = Field(default="", description="Secondary reference unit when dual units are active (e.g. 'м2').")
    alt_unit_price_rub: float | None = Field(
        default=None,
        description="Regular retail price per alt_unit (price_alt.retail) when dual units are active.",
    )
    alt_unit_card_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional 'Карта Петрович' price per alt_unit (price_alt.gold) when strictly below "
            "alt_unit_price_rub or when alt_unit_price_rub is absent."
        ),
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when actively purchasable (is_can_buy and is_active), False when unavailable, None if unknown.",
    )
    supply_on_order: bool = Field(
        default=False,
        description="True when purchasable via supply/sales floor rather than main warehouse.",
    )
    supply_days: int | None = Field(default=None, description="Estimated supply lead time in days when reported.")
    weight_kg: float | None = Field(default=None, description="Item weight in kilograms when reported positively.")
    rating: float | None = Field(
        default=None,
        description="Average buyer rating on the 1..5 scale; None when unrated (0 reviews) or absent.",
    )
    review_count: int | None = Field(default=None, description="Number of buyer reviews reported upstream.")
    category_path: list[str] = Field(default_factory=list, description="Catalog breadcrumb titles from root to leaf.")
    description: str = Field(default="", description="Plain-text product description when present.")
    specs: list[PetrovichSpec] = Field(default_factory=list, description="Normalized technical specifications.")
    url: str = Field(default="", description="Canonical product page URL on https://moscow.petrovich.ru.")
    image: str = Field(default="", description="Primary product image URL on https://cs.p-static.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class PetrovichSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the Petrovich drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class PetrovichSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``petrovich_selfcheck``."""

    connector: str = Field(default="petrovich", description="Connector name.")
    checks: dict[str, PetrovichSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
