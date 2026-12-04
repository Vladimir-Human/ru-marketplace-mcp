"""Typed responses for the Plati.market (plati.market / plati.ru) connector.

Every field carries a semantic description so an LLM agent can decide whether
the response answers the question without guessing at upstream field names.
Non-RUB prices stay in ``price_native`` + ``currency`` with ``price_rub=None``,
and missing or out-of-stock prices are always ``None`` — never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Plati.market search, card, and selfcheck responses.
# SCOPE: Public wire schemas with currency discipline, digital delivery-type clarity, and zero buyer PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-PLATI; M-SOURCES; R-PLATI-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# PlatiOptionVariant: One selectable edition/tier variant on a product card.
# PlatiOptionGroup: One selectable option group (e.g. edition, region, duration).
# PlatiProduct: Normalized digital catalog listing returned by plati_search.
# PlatiSearchResponse: Paginated search response envelope.
# PlatiCardResponse: Detailed product card with seller stats, delivery type, region, and option tiers.
# PlatiSelfcheckEntry/PlatiSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Plati.market response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class PlatiOptionVariant(BaseModel):
    """One selectable edition, region, or duration option on a Plati.market product card."""

    label: str = Field(
        default="", description="Human-readable variant label shown to the buyer (e.g. edition or term)."
    )
    price_modifier: str = Field(
        default="",
        description="Upstream price delta for selecting this option (e.g. '+1500.0 RUB'), when non-zero.",
    )
    is_default: bool = Field(default=False, description="True when this variant is selected by default.")


class PlatiOptionGroup(BaseModel):
    """One buyer-selectable option group on a Plati.market product card."""

    label: str = Field(default="", description="Option group heading (e.g. 'Выберите издание', 'Регион').")
    option_type: str = Field(default="", description="Upstream option control type (e.g. 'radio', 'select', 'text').")
    required: bool = Field(default=False, description="Whether the buyer must pick/fill this option at checkout.")
    variants: list[PlatiOptionVariant] = Field(
        default_factory=list,
        description="Selectable variants in this option group (empty for free-text buyer inputs).",
    )


class PlatiProduct(BaseModel):
    """One Plati.market digital listing as returned by ``plati_search``."""

    product_id: str = Field(
        default="", description="Numeric Digiseller/Plati product id — pass to plati_card for details."
    )
    title: str = Field(default="", description="Listing title (ru-RU preferred) preserving edition/delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current price in Russian rubles when upstream quoted RUB for an available item. "
            "None for non-RUB quotes (check price_native + currency), unavailable items, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Current price in the upstream non-RUB currency (e.g. USD, EUR) when currency != 'RUB'. "
            "None for RUB quotes, unavailable items, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code reported by upstream for this quote (e.g. 'RUB', 'USD', 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Pre-discount ruble price when on RUB promotion — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage reported or derived on an active promotion — {MARKETPLACE_PRICE_WORDING}.",
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Detected digital delivery/access form from title cues: 'offline_activation', 'shared_account', "
            "'rental', 'account', 'key', 'gift', 'subscription', 'topup', 'activation', or None when unstated. "
            "Check this before comparing prices: rentals and offline activations cost far less than standalone keys."
        ),
    )
    region: str | None = Field(
        default=None,
        description="Explicit activation region extracted from the title (e.g. 'RU', 'CIS', 'GLOBAL', 'TR'), or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when upstream lists the item as available, False when unavailable/OOS, None when unstated.",
    )
    sales_count: int | None = Field(
        default=None,
        description="Total sales reported upstream (lower bound when seller caps displayed count); None when absent.",
    )
    seller_name: str = Field(
        default="",
        description="Public digital marketplace merchant storefront alias on Plati.market (Digiseller).",
    )
    seller_id: str = Field(default="", description="Numeric Digiseller merchant id.")
    url: str = Field(default="", description="Canonical listing URL on https://plati.market.")
    image: str = Field(default="", description="Preview image URL from Digiseller's CDN when present.")


class PlatiSearchResponse(BaseModel):
    """Paginated search result page from Plati.market's Digiseller catalog API."""

    query: str = Field(default="", description="Trimmed search query sent to Plati.market.")
    currency: str = Field(default="RUB", description="Requested quote currency ('RUB', 'USD', or 'EUR').")
    sort: str = Field(default="popularity", description="Sort order applied: popularity, price_asc, or price_desc.")
    page: int = Field(default=1, description="1-based page number of this result slice.")
    total_available: int | None = Field(
        default=None,
        description="Total matching listings upstream reports (total_count), when provided.",
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist beyond this slice.")
    returned: int = Field(default=0, description="Number of listings in items.")
    items: list[PlatiProduct] = Field(default_factory=list, description="Listings on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class PlatiCardResponse(BaseModel):
    """Full digital product card from Digiseller/Plati's public product data API."""

    product_id: str = Field(default="", description="Numeric Digiseller/Plati product id.")
    title: str = Field(default="", description="Full listing title preserving edition and delivery wording.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Current ruble price for an in-stock RUB quote. "
            "None for non-RUB quotes (see price_native + currency), out-of-stock items, or missing prices — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Current non-RUB price (e.g. USD, EUR) when upstream currency is not RUB. "
            "None for RUB quotes, out-of-stock items, or missing prices — never 0."
        ),
    )
    currency: str | None = Field(
        default=None,
        description="ISO currency code reported upstream for this card quote (e.g. 'RUB', 'USD', 'EUR').",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Pre-discount ruble price when on RUB promotion — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Discount percentage when on promotion — {MARKETPLACE_PRICE_WORDING}.",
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
        description="Explicit activation region extracted from title/options (e.g. 'RU', 'CIS', 'GLOBAL'), or None.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when available (is_available=1), False when unavailable (is_available=0), None if unknown.",
    )
    sales_count: int | None = Field(
        default=None,
        description="Total sales reported in product statistics; None when hidden or absent.",
    )
    good_feedback: int | None = Field(
        default=None,
        description="Count of positive buyer reviews reported upstream; None when hidden or absent.",
    )
    bad_feedback: int | None = Field(
        default=None,
        description="Count of negative buyer reviews reported upstream; None when hidden or absent.",
    )
    refunds_count: int | None = Field(
        default=None,
        description="Count of refunds reported upstream; None when hidden or absent.",
    )
    seller_name: str = Field(
        default="",
        description="Public digital marketplace merchant storefront alias on Plati.market (Digiseller).",
    )
    seller_id: str = Field(default="", description="Numeric Digiseller merchant id.")
    unit_desc: str = Field(
        default="",
        description="Unit pricing description for top-up/balance items (e.g. '20 рублей = 21.4 RUB'), when present.",
    )
    edition_options: list[PlatiOptionGroup] = Field(
        default_factory=list,
        description="Selectable edition, region, or duration option groups (may change checkout price).",
    )
    description: str = Field(default="", description="Plain-text product description (HTML stripped, bounded length).")
    additional_info: str = Field(
        default="",
        description="Additional delivery/activation notes (HTML stripped, bounded length).",
    )
    url: str = Field(default="", description="Canonical listing URL on https://plati.market.")
    image: str = Field(default="", description="Primary preview image URL when present.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class PlatiSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the Plati.market drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class PlatiSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``plati_selfcheck``."""

    connector: str = Field(default="plati", description="Connector name.")
    checks: dict[str, PlatiSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
