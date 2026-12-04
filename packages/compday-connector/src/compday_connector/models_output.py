"""Typed responses for the CompDay.ru connector.

CompDay operates dual pricing verified live on product cards and checkout JS
(``page.ext.js``): a higher regular/non-cash price (``b.card.price``, labelled
«Цена:», used for bank card, online, credit and cashless payments) and a lower
cash-only discounted price (``b.actual.cash.price``, labelled «Цена со скидкой:»).

Critically, CompDay's search listing renders ONLY the cash-only discounted price
(``b.actual.price`` == card's ``b.actual.cash.price``). To preserve payment-method
truth (R-NO-FABRICATION / R-COMPARE-CONDITIONAL-PRICE), ``price_rub`` holds ONLY
the regular non-cash price (always ``None`` on search rows; populated on cards),
while ``price_cash_rub`` holds the cash-only discounted price.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card and selfcheck outputs for CompDay preserving cash vs card price semantics.
# SCOPE: Public Pydantic models with zero personal-data fields and explicit missing-price null semantics.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-COMPDAY; M-SOURCES; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-MARKETPLACE-PRICE-WORDING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Diagnostics envelope for CompDay responses.
# CompdayProduct: One search listing row (cash-only price; card price lives on the product card).
# CompdaySearchResponse: Paginated search results over CompDay's rendered listing.
# CompdayCardResponse: Product card carrying separate regular/non-cash and cash-only prices plus specs.
# CompdaySelfcheckEntry: One tri-state selfcheck sub-check result.
# CompdaySelfcheckResponse: Aggregate tri-state selfcheck report.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics envelope identifying the CompDay extraction path."""

    extraction: str = Field(
        default="ssr",
        description="How data was extracted: 'ssr' (server-rendered CompDay HTML).",
    )


class CompdayProduct(BaseModel):
    """One CompDay.ru product row from ``/search/?q=...``.

    Search rows show only the cash-payment discounted price (``price_cash_rub``);
    ``price_rub`` stays ``None`` until ``compday_card`` reads the card's regular
    non-cash price.
    """

    product_id: str = Field(
        default="",
        description="CompDay numeric product id (from catItem<id> / <id>.htm); pass with url to compday_card.",
    )
    title: str = Field(default="", description="Product title as shown in search results.")
    description: str = Field(default="", description="Short spec summary rendered on the search tile.")
    category_path: str = Field(
        default="",
        description="URL category path (e.g. 'komplektuyuszie/protsessory' vs 'igrovye-kompyutery').",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular non-cash (card/online) price in roubles. Always None on CompDay search rows because "
            "search tiles display only the cash-only discounted price — call compday_card to read price_rub. "
            "Never 0 when absent."
        ),
    )
    price_cash_rub: float | None = Field(
        default=None,
        description=(
            "Cash-only discounted price in roubles displayed on the search tile (b.actual.price, matching the "
            "card's «Цена со скидкой» / b.actual.cash.price). Requires paying in cash; None when absent, never 0."
        ),
    )
    price_kind: str | None = Field(
        default=None,
        description="Price condition for this row: 'cash' when only the cash-only price is present, else None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description=(
            "True when the tile renders an active buy button (add2cart); None when stock is not stated. "
            "Call compday_card for the delivery window (e.g. 'Сегодня' vs 'через 1-2 дня')."
        ),
    )
    url: str = Field(default="", description="Canonical CompDay product card URL.")
    image: str = Field(default="", description="Product thumbnail image URL on compday.ru.")


class CompdaySearchResponse(BaseModel):
    """Search response from ``https://www.compday.ru/search/?q=...``."""

    query: str = Field(default="", description="Search query echoed back by CompDay.")
    page: int = Field(default=1, description="1-based page slice returned by this call.")
    page_count: int = Field(default=0, description="Total pages for the requested limit across rendered items.")
    total_available: int | None = Field(
        default=None,
        description="Total matching items reported by CompDay (h1 data-total or parsed count).",
    )
    has_next_page: bool = Field(default=False, description="Whether further items exist beyond this page slice.")
    returned: int = Field(default=0, description="Number of products returned in items.")
    items: list[CompdayProduct] = Field(
        default_factory=list,
        description="Products in this page slice, in CompDay's rendered order.",
    )
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata and warnings.")


class CompdayCardResponse(BaseModel):
    """Product card detail from ``https://www.compday.ru/<category>/<id>.htm``."""

    product_id: str = Field(default="", description="CompDay numeric product code («КОД ТОВАРА»).")
    title: str = Field(default="", description="Product title.")
    description: str = Field(default="", description="Short announcement/summary below the product image.")
    category_path: str = Field(default="", description="Catalog category path from URL or breadcrumbs.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular non-cash price in roubles («Цена:», b.card.price — used for bank card, online, credit "
            "and cashless payments). None when absent, never 0, and never replaced by the cash-only price."
        ),
    )
    price_cash_rub: float | None = Field(
        default=None,
        description=(
            "Cash-only discounted price in roubles («Цена со скидкой:», b.actual.cash.price). Requires cash "
            "payment per checkout JS; can be 14–52% below price_rub. None when absent, never 0."
        ),
    )
    price_old_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference price (i.price.old), when shown — {MARKETPLACE_PRICE_WORDING}.",
    )
    price_kind: str | None = Field(
        default=None,
        description="'regular' when price_rub is present, 'cash' when only price_cash_rub is present, else None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description=(
            "Availability boolean: True when available today or within short delivery ('Сегодня', 'через 1-2 дня') "
            "with a buy button, False when explicitly out of stock, None when undetermined."
        ),
    )
    availability_text: str = Field(
        default="",
        description="Exact availability string after «Товар доступен:» (e.g. 'Сегодня', 'через 1-2 дня').",
    )
    specs: dict[str, str] = Field(
        default_factory=dict,
        description="Specification table key/value pairs from #tab-specs (socket, cores, clocks, OEM/BOX, etc.).",
    )
    url: str = Field(default="", description="Canonical CompDay product card URL.")
    image: str = Field(default="", description="Main product image URL on compday.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation metadata and warnings.")


class CompdaySelfcheckEntry(SelfCheckEntryBase):
    detail: str = Field(default="", description="Compact observation from this sub-check.")


class CompdaySelfcheckResponse(SelfCheckResponseBase):
    connector: str = Field(default="compday", description="Connector canonical name.")
    checks: dict[str, CompdaySelfcheckEntry] = Field(
        default_factory=dict,
        description="Per-family probe results ('search' and 'card').",
    )
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="TTL cache counters for this process.")


# END_BLOCK_OUTPUT_MODELS
