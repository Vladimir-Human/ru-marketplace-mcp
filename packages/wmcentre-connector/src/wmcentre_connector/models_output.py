"""Typed responses for the WMCentre (wmcentre.net / wmcentre.su) connector.

Every field carries a semantic description so an LLM agent can decide whether
the response answers the question without guessing at upstream DOM markup.
Non-RUB prices stay in ``price_native`` + ``currency`` with ``price_rub=None``,
and missing or out-of-stock prices are always ``None`` — never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for WMCentre search, card, and selfcheck responses.
# SCOPE: Public wire schemas with currency discipline, digital delivery clarity, and zero buyer PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-WMCENTRE; M-SOURCES; R-WMCENTRE-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# WmcentreProduct: Normalized digital listing row returned by wmcentre_search.
# WmcentreSearchResponse: Paginated search response envelope.
# WmcentreCardResponse: Detailed product card parsed from <article class="node"> with aggregate review counters only.
# WmcentreSelfcheckEntry/WmcentreSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one WMCentre response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class WmcentreProduct(BaseModel):
    """One WMCentre digital catalog listing as returned by ``wmcentre_search``."""

    product_id: str = Field(default="", description="Numeric Digiseller/WMCentre item id — pass to wmcentre_card.")
    title: str = Field(default="", description="Listing title preserving edition and delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Visible ruble price when quoted in RUB for an available listing. "
            "None for non-RUB quotes (see price_native + currency), unavailable items, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Visible price in a non-RUB currency (USD/EUR) when currency != 'RUB'. "
            "None for RUB quotes, unavailable items, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code detected from the visible price block ('RUB', 'USD', or 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when shown — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Detected digital delivery/access form from category path and title cues: "
            "'offline_activation', 'shared_account', 'rental', 'account', 'key', 'gift', "
            "'subscription', 'topup', 'activation', or None when unstated."
        ),
    )
    region: str | None = Field(
        default=None,
        description="Explicit activation region extracted from the title (e.g. 'RU', 'CIS', 'GLOBAL'), or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when listed in active search results, False when unavailable/OOS, None when unknown.",
    )
    sales_count: int | None = Field(
        default=None,
        description=(
            "Exact or lower-bound sales integer when unambiguous (e.g. '100+' -> 100). "
            "None for qualitative ranges like 'менее 10' — check sales_label instead of guessing."
        ),
    )
    sales_label: str = Field(
        default="",
        description="Raw sales indicator shown by WMCentre (e.g. '100+', 'менее 10').",
    )
    seller_name: str = Field(
        default="",
        description="Public digital marketplace merchant storefront alias on WMCentre (Digiseller).",
    )
    category_path: list[str] = Field(
        default_factory=list,
        description="Catalog breadcrumb segments from the search row (e.g. ['Игры', 'PlayStation', 'Аккаунты']).",
    )
    url: str = Field(default="", description="Canonical listing URL on https://wmcentre.su.")
    image: str = Field(default="", description="Preview image URL from Digiseller's CDN when present.")


class WmcentreSearchResponse(BaseModel):
    """Paginated search result page from WMCentre's public SSR catalog."""

    query: str = Field(default="", description="Trimmed search query sent to WMCentre.")
    page: int = Field(default=1, description="1-based page number of this result slice.")
    total_available: int | None = Field(
        default=None,
        description="Total matching listings reported in the catalog header ('Товары (N)'), when present.",
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist in the pager.")
    returned: int = Field(default=0, description="Number of listings in items.")
    items: list[WmcentreProduct] = Field(default_factory=list, description="Listings on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class WmcentreCardResponse(BaseModel):
    """Full digital product card parsed from WMCentre's ``<article class='node'>`` markup."""

    product_id: str = Field(default="", description="Numeric Digiseller/WMCentre item id.")
    title: str = Field(default="", description="Full listing title preserving edition and delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Visible ruble price in the buy panel for an available RUB listing. "
            "None for non-RUB quotes (see price_native + currency), out-of-stock cards, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Visible non-RUB price (USD/EUR) when currency != 'RUB'. "
            "None for RUB quotes, out-of-stock cards, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code detected from the visible price panel ('RUB', 'USD', or 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount ruble price when shown — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Detected digital delivery/access form: 'offline_activation', 'shared_account', 'rental', 'account', "
            "'key', 'gift', 'subscription', 'topup', 'activation', or None when unstated."
        ),
    )
    region: str | None = Field(
        default=None,
        description="Explicit activation region extracted from title/description, or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when schema.org InStock and buy button active, False when OutOfStock/ended, else None.",
    )
    sales_count: int | None = Field(
        default=None,
        description="Exact or lower-bound sales integer when unambiguous ('100+' -> 100); None for 'менее 10'.",
    )
    sales_label: str = Field(default="", description="Raw sales indicator shown on the card (e.g. '100+', 'менее 10').")
    refunds_count: int | None = Field(default=None, description="Number of refunds reported on the card.")
    review_count: int | None = Field(default=None, description="Total number of reviews reported on the card.")
    good_feedback: int | None = Field(
        default=None,
        description="Aggregate positive review count (.good_st); None when absent.",
    )
    bad_feedback: int | None = Field(
        default=None,
        description="Aggregate negative review count (.bad_st); None when absent.",
    )
    seller_name: str = Field(
        default="",
        description="Public digital marketplace merchant storefront alias on WMCentre (Digiseller).",
    )
    updated_at: str = Field(default="", description="Last stock update date shown on the card, when present.")
    description: str = Field(default="", description="Plain-text product description (HTML stripped, bounded length).")
    url: str = Field(default="", description="Canonical listing URL on https://wmcentre.su.")
    image: str = Field(default="", description="Primary preview image URL from Digiseller's CDN when present.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class WmcentreSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the WMCentre drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class WmcentreSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``wmcentre_selfcheck``."""

    connector: str = Field(default="wmcentre", description="Connector name.")
    checks: dict[str, WmcentreSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
