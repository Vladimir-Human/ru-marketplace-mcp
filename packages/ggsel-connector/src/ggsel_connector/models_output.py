"""Typed responses for the GGSel (ggsel.net) connector.

Every field carries a semantic description so an LLM agent can decide whether
the response answers the question without guessing at upstream field names.
Non-RUB prices stay in ``price_native`` + ``currency`` with ``price_rub=None``,
and missing or inactive prices are always ``None`` — never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for GGSel search, card, and selfcheck responses.
# SCOPE: Public wire schemas with currency discipline, content-type delivery clarity, and zero buyer PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-GGSEL; M-SOURCES; R-GGSEL-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# GgselOptionVariant/GgselOptionGroup: Selectable edition, region, or duration options on cards.
# GgselProduct: Normalized digital listing returned by ggsel_search.
# GgselSearchResponse: Cursor-paginated search response envelope.
# GgselCardResponse: Detailed product card with seller stats, delivery type, region, options, and breadcrumbs.
# GgselSelfcheckEntry/GgselSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one GGSel response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class GgselOptionVariant(BaseModel):
    """One selectable edition, region, or duration variant on a GGSel product card."""

    label: str = Field(default="", description="Variant label shown to the buyer (e.g. edition or term).")
    price_modifier: str = Field(
        default="",
        description="Price modifier reported upstream (e.g. '+1800.0 RUB'), when present.",
    )
    is_default: bool = Field(default=False, description="True when this variant is selected by default.")


class GgselOptionGroup(BaseModel):
    """One buyer-selectable option group on a GGSel product card."""

    label: str = Field(default="", description="Option group heading (e.g. 'Выберите издание', 'Срок подписки').")
    option_type: str = Field(default="", description="Upstream option control type (e.g. 'radio', 'text').")
    required: bool = Field(default=False, description="Whether the buyer must fill/select this option at checkout.")
    variants: list[GgselOptionVariant] = Field(
        default_factory=list,
        description="Selectable variants in this option group.",
    )


class GgselProduct(BaseModel):
    """One GGSel digital listing as returned by ``ggsel_search``."""

    product_id: str = Field(default="", description="Numeric GGSel product id (id_goods) — pass to ggsel_card.")
    title: str = Field(default="", description="Listing title preserving edition and delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current ruble price (price_wmr) for an active RUB quote. "
            "None for non-RUB quotes (see price_native + currency), inactive items, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Current price in a non-RUB currency (USD via price_wmz, EUR via price_wme) when currency != 'RUB'. "
            "None for RUB quotes, inactive items, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code of the quoted price ('RUB', 'USD', or 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through reference/catalog ruble price when higher than price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Digital delivery/access form derived from upstream content_type_id and title cues: "
            "'offline_activation', 'shared_account', 'rental', 'account', 'key', 'gift', 'subscription', "
            "'topup', 'activation', 'dlc', or None when unstated."
        ),
    )
    content_type_id: int | None = Field(
        default=None,
        description="Raw GGSel content_type_id (e.g. 2=key, 48=gift, 31=offline account, 25=rental, 1=account).",
    )
    region: str | None = Field(
        default=None,
        description="Explicit activation region extracted from the title (e.g. 'RU', 'CIS', 'GLOBAL'), or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when active (is_active=true), False when inactive/out-of-stock, None when unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream flags the listing as preorder.")
    instant_delivery: bool = Field(
        default=False,
        description="True when upstream marks automated instant delivery (autoselling=true).",
    )
    sales_count: int | None = Field(
        default=None,
        description="Cumulative sales count reported upstream (cnt_sell); None when absent.",
    )
    unit_desc: str = Field(
        default="",
        description="Unit label for variable-quantity top-up/currency items (e.g. 'Steam RUB'), when present.",
    )
    url: str = Field(default="", description="Canonical listing URL on https://ggsel.net.")
    image: str = Field(default="", description="Primary preview image URL on https://img.ggsel.net when present.")


class GgselSearchResponse(BaseModel):
    """Cursor-paginated search result page from GGSel's public catalog search API."""

    query: str = Field(default="", description="Trimmed search query sent to GGSel.")
    currency: str = Field(default="RUB", description="Requested quote currency ('RUB', 'USD', or 'EUR').")
    sort: str = Field(
        default="popularity",
        description="Sort order applied: popularity, sales, price_asc, price_desc, or rating.",
    )
    total_available: int | None = Field(
        default=None,
        description="Total matching listings upstream reports (total), when provided.",
    )
    has_next_page: bool = Field(default=False, description="Whether more listings follow via next_cursor.")
    next_cursor: str | None = Field(
        default=None,
        description="Opaque search_after cursor JSON string to pass as cursor on the next ggsel_search call.",
    )
    returned: int = Field(default=0, description="Number of listings in items.")
    items: list[GgselProduct] = Field(default_factory=list, description="Listings on this slice in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class GgselCardResponse(BaseModel):
    """Full digital product card from GGSel's public product detail API."""

    product_id: str = Field(default="", description="Numeric GGSel product id (id_goods).")
    title: str = Field(default="", description="Full listing title preserving edition and delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current ruble price (price_wmr) for an active RUB quote. "
            "None for non-RUB quotes (see price_native + currency), inactive items, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Current non-RUB price (USD/EUR) when currency != 'RUB'. "
            "None for RUB quotes, inactive items, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code of the quoted price ('RUB', 'USD', or 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Reference/pre-discount ruble price when higher than price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage derived from price_rub and old_price_rub — {MARKETPLACE_PRICE_WORDING}.",
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Digital delivery/access form derived from upstream content_type_id and title cues: "
            "'offline_activation', 'shared_account', 'rental', 'account', 'key', 'gift', 'subscription', "
            "'topup', 'activation', 'dlc', or None when unstated."
        ),
    )
    content_type_id: int | None = Field(default=None, description="Raw upstream GGSel content_type_id.")
    region: str | None = Field(
        default=None,
        description="Explicit activation region extracted from title/description, or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when active (is_active=true), False when inactive/out-of-stock, None when unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream flags the listing as preorder.")
    instant_delivery: bool = Field(
        default=False,
        description="True when upstream marks automated instant delivery (autoselling=true).",
    )
    rating: float | None = Field(
        default=None,
        description="Product rating on the 0..5 scale; None when unrated or absent.",
    )
    sales_count: int | None = Field(default=None, description="Product cumulative sales count (cnt_sell).")
    good_feedback: int | None = Field(
        default=None,
        description="Positive buyer review count for this product (cnt_goodresponses); None when absent.",
    )
    bad_feedback: int | None = Field(
        default=None,
        description="Negative buyer review count for this product (cnt_badresponses); None when absent.",
    )
    seller_name: str = Field(
        default="",
        description="Public digital marketplace merchant storefront alias on GGSel.",
    )
    seller_id: str = Field(default="", description="Numeric GGSel merchant id.")
    seller_rating: float | None = Field(default=None, description="Merchant overall rating on the 0..5 scale.")
    category_path: list[str] = Field(
        default_factory=list,
        description="Catalog breadcrumb titles from root category to leaf.",
    )
    edition_options: list[GgselOptionGroup] = Field(
        default_factory=list,
        description="Selectable edition, region, or duration option groups (may change checkout price).",
    )
    description: str = Field(default="", description="Plain-text product description (HTML stripped, bounded length).")
    additional_info: str = Field(default="", description="Additional delivery notes (HTML stripped, bounded length).")
    url: str = Field(default="", description="Canonical listing URL on https://ggsel.net.")
    image: str = Field(default="", description="Primary preview image URL on https://img.ggsel.net when present.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class GgselSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the GGSel drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class GgselSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``ggsel_selfcheck``."""

    connector: str = Field(default="ggsel", description="Connector name.")
    checks: dict[str, GgselSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
