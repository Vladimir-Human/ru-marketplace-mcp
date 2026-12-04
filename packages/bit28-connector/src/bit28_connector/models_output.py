"""Typed responses for the 28BIT.ru connector.

28BIT displays one retail price (``розничная``) on both search tiles and product
cards, plus an optional struck-through compare price (upstream emits ``0 ₽``
when no compare price exists — always normalized to ``None``). Per 28BIT's
payment tab (verified live 2026-12-03), individual buyers pay in cash on
delivery or pickup while bank card payment is temporarily unavailable; this
condition travels explicitly in ``price_kind='cash'`` and ``payment_summary``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, review and selfcheck outputs for 28BIT without personal data.
# SCOPE: Public Pydantic models with explicit null-price boundaries, cash-only disclosure and no author names.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-BIT28; M-SOURCES; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-MARKETPLACE-PRICE-WORDING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics envelope for 28BIT responses.
# Bit28Product: One search listing row from 28bit.ru/search/.
# Bit28SearchResponse: Paginated search results from 28bit.ru.
# Bit28Review: One buyer review extracted from product card schema.org microdata (author stripped).
# Bit28CardResponse: Product card with visible buy-panel pricing, stock, specs and reviews.
# Bit28SelfcheckEntry: One tri-state selfcheck sub-check result.
# Bit28SelfcheckResponse: Aggregate tri-state selfcheck report.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics envelope identifying the 28BIT extraction path."""

    extraction: str = Field(
        default="ssr",
        description="How data was extracted: 'ssr' (server-rendered 28BIT Webasyst HTML).",
    )


class Bit28Product(BaseModel):
    """One 28BIT.ru product row from ``https://28bit.ru/search/?query=...``."""

    product_id: str = Field(default="", description="28BIT internal numeric product id.")
    sku: str = Field(default="", description="28BIT catalog article/SKU («Артикул»).")
    slug: str = Field(default="", description="URL slug of the product card — pass to bit28_card.")
    title: str = Field(default="", description="Product title as displayed on the search tile.")
    brand: str = Field(default="", description="Brand listed in the tile feature preview, when shown.")
    warranty: str = Field(default="", description="Warranty duration shown on the tile (e.g. '12 мес.').")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Displayed retail price in roubles (retail tier «розничная», .js-product-price). Per 28BIT's "
            "payment policy for individuals, checkout is cash-only on delivery or pickup (see price_kind='cash'). "
            "Never reduced by loyalty bonuses. None when out of stock or absent, never 0."
        ),
    )
    price_old_rub: float | None = Field(
        default=None,
        description=(
            f"Struck-through compare price (.js-product-compare-price), when shown — {MARKETPLACE_PRICE_WORDING}. "
            "Upstream '0 ₽' placeholders are normalized to None."
        ),
    )
    price_kind: str | None = Field(
        default=None,
        description="Payment condition for price_rub: 'cash' (28BIT individual cash-only policy) when priced, else None.",
    )
    bonus_points: int | None = Field(
        default=None,
        description="Loyalty bonus points advertised on the tile (1 point = 1 RUB toward future orders; not deducted from price_rub).",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when .stock.in-stock («В наличии»), False when .stock.out-of-stock («Нет в наличии»), else None.",
    )
    availability_text: str = Field(default="", description="Stock status label (e.g. 'В наличии', 'Нет в наличии').")
    rating: float | None = Field(
        default=None,
        description="Average rating 1..5 when the item has reviews; None for unrated items (upstream '0.0' with 0 reviews).",
    )
    review_count: int | None = Field(default=None, description="Number of written reviews on 28BIT.")
    url: str = Field(default="", description="Canonical 28BIT product card URL.")
    image: str = Field(
        default="", description="Product thumbnail URL on 28bit.ru (blank when only placeholder dummy.svg)."
    )


class Bit28SearchResponse(BaseModel):
    """Paginated search response from ``https://28bit.ru/search/?query=...``."""

    query: str = Field(default="", description="Search query echoed back by 28BIT.")
    page: int = Field(default=1, description="1-based page number requested from 28BIT.")
    page_count: int | None = Field(default=None, description="Highest page number visible in pagination links.")
    total_available: int | None = Field(
        default=None,
        description="Total matching products reported in «Найдено N товаров».",
    )
    has_next_page: bool = Field(default=False, description="Whether pagination indicates another page.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[Bit28Product] = Field(default_factory=list, description="Products on this page, in display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata and warnings.")


class Bit28Review(BaseModel):
    """One buyer review from the card's server-rendered schema.org microdata (author omitted)."""

    rating: int | None = Field(default=None, description="Star rating 1..5 given by the reviewer.")
    date: str = Field(default="", description="Publication date (YYYY-MM-DD).")
    comment: str = Field(default="", description="Plain-text review body.")


class Bit28CardResponse(BaseModel):
    """Product card detail from ``https://28bit.ru/<slug>/``."""

    product_id: str = Field(default="", description="28BIT internal numeric product id.")
    sku: str = Field(default="", description="28BIT catalog article/SKU.")
    slug: str = Field(default="", description="URL slug of this product card.")
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Brand name from specs or schema.org Brand.")
    warranty: str = Field(default="", description="Warranty duration from product specifications.")
    mpn: str = Field(default="", description="Manufacturer part number («Код производителя»), e.g. '100-000001404'.")
    description: str = Field(default="", description="Plain-text product description.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Visible retail price in roubles from the buy panel (.m28-product-buy-panel__prices). Never reads "
            "stale schema.org prices on out-of-stock cards, and never deducts pickup discounts or bonuses. "
            "None when unavailable/out of stock, never 0."
        ),
    )
    price_old_rub: float | None = Field(
        default=None,
        description=(
            f"Struck-through compare price from the buy panel, when shown — {MARKETPLACE_PRICE_WORDING}. "
            "Upstream '0 ₽' placeholders are normalized to None."
        ),
    )
    price_kind: str | None = Field(
        default=None,
        description="'cash' when the payment tab states cash-only for individuals, 'regular' if card payment is open, None when unpriced.",
    )
    pickup_discount_rub: float | None = Field(
        default=None,
        description="Optional pickup discount advertised on the card (e.g. 'Выгода 100 ₽'); kept separate from price_rub.",
    )
    bonus_points: int | None = Field(
        default=None,
        description="Loyalty bonus points shown on an in-stock card; omitted when the bonus panel is hidden.",
    )
    payment_summary: str = Field(
        default="",
        description="Individual-buyer payment note from the card's «Оплата» tab.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when .stock.in-stock («В наличии»), False when .stock.out-of-stock («Нет в наличии»), else None.",
    )
    availability_text: str = Field(default="", description="Stock label shown in the buy panel.")
    delivery_text: str = Field(default="", description="Short fulfillment/pickup window (e.g. 'сегодня').")
    rating: float | None = Field(default=None, description="Average rating 1..5 from AggregateRating when rated.")
    review_count: int | None = Field(default=None, description="Total review count reported on the card.")
    specs: dict[str, str] = Field(
        default_factory=dict,
        description="Specification key/value pairs from #product-tab-features (tooltip help text excluded).",
    )
    reviews: list[Bit28Review] = Field(
        default_factory=list,
        description="Server-rendered reviews from schema.org Review microdata (author identities excluded).",
    )
    url: str = Field(default="", description="Canonical 28BIT product card URL.")
    image: str = Field(default="", description="Primary product image URL on 28bit.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata and warnings.")


class Bit28SelfcheckEntry(SelfCheckEntryBase):
    detail: str = Field(default="", description="Compact observation from this sub-check.")


class Bit28SelfcheckResponse(SelfCheckResponseBase):
    connector: str = Field(default="bit28", description="Connector canonical name.")
    checks: dict[str, Bit28SelfcheckEntry] = Field(
        default_factory=dict,
        description="Per-family probe results ('search' and 'card').",
    )
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="TTL cache counters for this process.")


# END_BLOCK_OUTPUT_MODELS
