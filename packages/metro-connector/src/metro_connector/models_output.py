"""Typed output models for the Metro Cash & Carry Russia (online.metro-cc.ru) connector.

Metro-specific grocery price-truth invariants:
  - ``price_rub`` is ALWAYS the single-unit online retail price in roubles
    (``stocks[0].prices.price``) — NEVER a wholesale tier («от 3 шт» / «от 12 шт» /
    «от 1.1 кг») and NEVER an in-store-only price. Missing, zero, or out-of-stock
    prices are ``None``, never ``0``.
  - Bulk wholesale tiers (``online_levels`` for online orders, ``levels`` for
    in-store TC purchases) live strictly in ``wholesale_tiers`` plus summary
    fields ``wholesale_price_rub`` / ``wholesale_min_qty`` / ``wholesale_channel``.
  - In-store Metro TC single-unit prices (``prices.offline.price``) live in
    ``offline_price_rub`` (with ``offline_price_unit`` noting ``"per_kg"`` on
    weighed items where Metro quotes per-kg offline).
  - Weighed items (``packing.type == "кг"``) expose the single-piece checkout
    price in ``price_rub`` (e.g. 507.6 ₽ for ~400g), explicit ``pack_size`` /
    ``weight_g``, and Metro's per-kg price in ``unit_price_rub`` (1269 ₽/kg).
  - Reviews omit all personal fields (``phone``, ``user_name``, ``partner_name``
    are never requested from GraphQL or exposed in schemas; R-NO-PERSONAL-DATA).
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed search, card, wholesale-tier, review, metadata, and selfcheck models for Metro.
# SCOPE: Public Pydantic output schemas with strict single-unit vs wholesale separation and zero personal fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/Field; stdlib typing.
# LINKS: M-METRO; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Provenance and health metadata with extraction mode.
# MetroPriceTierOut: One conditional bulk/wholesale tier («от N шт» or «от N кг»).
# MetroSpecOut: One product attribute label/value pair.
# MetroReviewOut: One anonymized buyer review (no author/phone/personal identity).
# MetroProductOut: Store evidence is internal; separate single-unit, wholesale, offline and unit prices.
# MetroSearchResponse: Paginated GraphQL search response with totals and validation metadata.
# MetroCardResponse: Full product detail with specs, barcodes, wholesale tiers, and anonymous reviews.
# MetroSelfcheckEntry/MetroSelfcheckResponse: Tri-state drift canary outputs.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any, Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Per-response provenance and extraction path for Metro GraphQL responses."""

    extraction: str = Field(
        default="",
        description="GraphQL route used: 'graphql_search' or 'graphql_card'.",
    )


class MetroPriceTierOut(BaseModel):
    """One conditional wholesale/bulk pricing tier («от N шт» or «от N кг») on Metro."""

    min_qty: float = Field(description="Minimum purchase quantity (pieces or kg) required to unlock this tier price.")
    price_rub: float = Field(description="Conditional per-unit or per-kg price in roubles at or above min_qty.")
    channel: str = Field(
        default="in_store",
        description="Where this bulk tier applies: 'online' (online_levels) or 'in_store' (TC levels).",
    )
    price_unit: str = Field(
        default="per_item",
        description="Unit this tier price applies to: 'per_item' or 'per_kg' (for weighed goods).",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Tier discount percentage when reported by Metro, {MARKETPLACE_PRICE_WORDING}.",
    )


class MetroSpecOut(BaseModel):
    """One product specification pair shown on a Metro product card."""

    label: str = Field(default="", description="Specification title (e.g. 'Жирность, %', 'Состав').")
    value: str = Field(default="", description="Specification value text.")


class MetroReviewOut(BaseModel):
    """One anonymized buyer review on Metro (all personal author/phone fields omitted)."""

    review_id: str = Field(default="", description="Upstream review identifier.")
    rating: float | None = Field(default=None, description="Star rating on the 1..5 scale.")
    text: str = Field(default="", description="Buyer review text (untrusted user-authored content).")
    reply: str = Field(default="", description="Store admin reply text when present.")
    created_at: str = Field(default="", description="ISO-8601 review timestamp when reported.")


class MetroProductOut(BaseModel):
    """One Metro catalog or search listing row."""

    # The requested store on MetroSearchResponse is not proof of the shop behind this price.
    quoted_store_id: int | None = Field(default=None, exclude=True, description="Store on the priced stock row.")
    # Public is_promo defaults to False even for absent flags. Only a native denial is evidence.
    promo_denial: Literal["confirmed", "conflicting"] | None = Field(default=None, exclude=True)
    product_id: str = Field(default="", description="Internal Metro catalog product id.")
    article: str = Field(default="", description="Metro article number (pass to metro_card for full detail).")
    slug: str = Field(default="", description="URL slug under /products/<slug> — pass to metro_card for full detail.")
    title: str = Field(default="", description="Product title as listed by Metro.")
    brand: str = Field(default="", description="Manufacturer/brand label when reported.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Single-unit online retail price in roubles (1 piece or 1 weighed pack). "
            "Never carries a bulk/wholesale tier («от N шт») or in-store-only price. "
            "None when absent, zero, or out of stock — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through online reference price in roubles, {MARKETPLACE_PRICE_WORDING}. Never quote as the price.",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Online promo discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_promo: bool = Field(default=False, description="True when Metro flags the online single-unit price as promo.")
    offline_price_rub: float | None = Field(
        default=None,
        description=(
            "Single-unit in-store Metro TC price in roubles when reported (check offline_price_unit: "
            "per-kg for weighed goods, per-item for packaged goods). Kept separate from online price_rub."
        ),
    )
    offline_price_unit: str = Field(
        default="",
        description="Unit for offline_price_rub: 'per_item', 'per_kg', or '' when absent.",
    )
    wholesale_price_rub: float | None = Field(
        default=None,
        description=(
            "Lowest conditional bulk/wholesale tier price («от N шт» / «от N кг») in roubles when Metro offers "
            "quantity tiers (prefers online tiers when present, else in-store TC tiers). Never quote as single-unit price."
        ),
    )
    wholesale_min_qty: float | None = Field(
        default=None,
        description="Minimum quantity (pieces or kg) required for wholesale_price_rub.",
    )
    wholesale_channel: str = Field(
        default="",
        description="Channel of wholesale_price_rub: 'online', 'in_store', or '' when no wholesale tiers exist.",
    )
    wholesale_price_unit: str = Field(
        default="",
        description="Unit of wholesale_price_rub: 'per_item', 'per_kg', or '' when absent.",
    )
    wholesale_tiers: list[MetroPriceTierOut] = Field(
        default_factory=list,
        description="All conditional quantity-discount tiers (online_levels and in-store TC levels).",
    )
    cashback_percent: float | None = Field(
        default=None,
        description="Cashback percentage when reported by Metro (never subtracted from price_rub).",
    )
    vat_percent: int | None = Field(default=None, description="VAT percentage reported on the store stock row.")
    unit: str = Field(default="", description="Upstream packing unit label (e.g. 'шт', 'кг').")
    pack_size: float | None = Field(
        default=None,
        description="Upstream packing size (e.g. 1.0 for 1 piece, or 0.4 kg for a ~400g weighed cut).",
    )
    price_unit: str = Field(
        default="",
        description="Pricing basis for price_rub: 'per_item', 'per_pack' (weighed piece), or 'per_kg'.",
    )
    weight_g: int | None = Field(
        default=None, description="Packaged or weighed-piece weight in grams when unambiguous."
    )
    volume_ml: int | None = Field(default=None, description="Packaged liquid volume in millilitres when unambiguous.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Normalized single-unit online price per 1 kg ('per_kg') or per 1 L ('per_l') when unambiguous.",
    )
    unit_price_basis: str = Field(
        default="",
        description="Denominator for unit_price_rub: 'per_kg', 'per_l', or '' when not calculable.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when eshop_availability is True and stock > 0 at this store, False when unavailable/zero, None if unknown.",
    )
    stock_qty: float | None = Field(default=None, description="Store stock quantity (pieces or kg).")
    availability: str = Field(
        default="",
        description="Displayed stock level text (e.g. 'Товара много', 'Товара мало', 'Заканчивается').",
    )
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    url: str = Field(default="", description="Canonical product page URL on https://online.metro-cc.ru.")
    image: str = Field(default="", description="Primary product image URL.")


class MetroSearchResponse(BaseModel):
    """Paginated search result from Metro GraphQL."""

    query: str = Field(default="", description="Search query as sent to Metro.")
    store_id: int = Field(default=10, description="Metro TC storeId queried (default 10 = Moscow).")
    page: int = Field(default=1, description="1-based page number.")
    total_available: int | None = Field(default=None, description="Total matching products reported by Metro.")
    has_next_page: bool = Field(default=False, description="Whether more result pages exist.")
    returned: int = Field(default=0, description="Number of items returned in this response.")
    items: list[MetroProductOut] = Field(default_factory=list, description="Matching products in Metro display order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class MetroCardResponse(BaseModel):
    """Full product detail from Metro GraphQL (including attributes, wholesale tiers, and anonymous reviews)."""

    product_id: str = Field(default="", description="Internal Metro catalog product id.")
    article: str = Field(default="", description="Metro article number.")
    slug: str = Field(default="", description="Product URL slug under /products/<slug>.")
    store_id: int = Field(default=10, description="Metro TC storeId queried.")
    quoted_store_id: int | None = Field(default=None, exclude=True, description="Node on the priced stock row.")
    title: str = Field(default="", description="Product title.")
    brand: str = Field(default="", description="Manufacturer/brand label.")
    category: str = Field(default="", description="Primary category label.")
    description: str = Field(default="", description="Bounded product description text.")
    barcodes: list[str] = Field(default_factory=list, description="EAN/barcodes reported by Metro.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Single-unit online retail price in roubles (1 piece or 1 weighed pack). "
            "Never carries a wholesale tier («от N шт») or in-store-only price. None when absent/zero/OOS — never 0."
        ),
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through online reference price in roubles, {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: float | None = Field(
        default=None,
        description=f"Online promo discount percentage badge, {MARKETPLACE_PRICE_WORDING}.",
    )
    is_promo: bool = Field(default=False, description="True when Metro flags the online single-unit price as promo.")
    offline_price_rub: float | None = Field(
        default=None,
        description="Single-unit in-store Metro TC price in roubles (check offline_price_unit for weighed goods).",
    )
    offline_price_unit: str = Field(default="", description="Unit for offline_price_rub: 'per_item', 'per_kg', or ''.")
    wholesale_price_rub: float | None = Field(
        default=None,
        description="Lowest conditional bulk/wholesale tier price («от N шт» / «от N кг») in roubles. Separate from price_rub.",
    )
    wholesale_min_qty: float | None = Field(default=None, description="Minimum quantity for wholesale_price_rub.")
    wholesale_channel: str = Field(
        default="", description="Channel of wholesale_price_rub: 'online', 'in_store', or ''."
    )
    wholesale_price_unit: str = Field(
        default="", description="Unit of wholesale_price_rub: 'per_item', 'per_kg', or ''."
    )
    wholesale_tiers: list[MetroPriceTierOut] = Field(
        default_factory=list,
        description="All conditional quantity-discount tiers (online_levels and in-store TC levels).",
    )
    cashback_percent: float | None = Field(
        default=None,
        description="Cashback percentage when reported (never subtracted from price_rub).",
    )
    vat_percent: int | None = Field(default=None, description="VAT percentage reported on the store stock row.")
    unit: str = Field(default="", description="Upstream packing unit label ('шт', 'кг').")
    pack_size: float | None = Field(default=None, description="Upstream packing size (pieces or kg).")
    price_unit: str = Field(default="", description="Pricing basis for price_rub: 'per_item', 'per_pack', or 'per_kg'.")
    weight_g: int | None = Field(
        default=None, description="Packaged or weighed-piece weight in grams when unambiguous."
    )
    volume_ml: int | None = Field(default=None, description="Packaged liquid volume in millilitres when unambiguous.")
    unit_price_rub: float | None = Field(
        default=None,
        description="Normalized single-unit online price per 1 kg ('per_kg') or per 1 L ('per_l') when unambiguous.",
    )
    unit_price_basis: str = Field(default="", description="Denominator for unit_price_rub: 'per_kg', 'per_l', or ''.")
    in_stock: bool | None = Field(
        default=None, description="True when available online at this store, False when OOS, None if unknown."
    )
    stock_qty: float | None = Field(default=None, description="Store stock quantity (pieces or kg).")
    availability: str = Field(default="", description="Displayed stock level text.")
    rating: float | None = Field(default=None, description="Average buyer rating on the 0..5 scale when rated.")
    rating_count: int | None = Field(
        default=None,
        description="Total star ratings count (Reviews.total) — includes ratings without written review text.",
    )
    review_count: int | None = Field(
        default=None,
        description="Written buyer review count (Reviews.totalReviews), typically smaller than rating_count.",
    )
    reviews: list[MetroReviewOut] = Field(
        default_factory=list,
        description="Up to 5 recent anonymized buyer reviews (personal author/phone fields omitted).",
    )
    specs: list[MetroSpecOut] = Field(
        default_factory=list,
        description="Product specifications/attributes (capped at 40 entries).",
    )
    url: str = Field(default="", description="Canonical product page URL on https://online.metro-cc.ru.")
    image: str = Field(default="", description="Primary product image URL.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and extraction metadata.")


class MetroSelfcheckEntry(SelfCheckEntryBase):
    """Per-probe diagnostic entry for Metro selfcheck."""

    detail: str = Field(default="", description="Concise probe observation.")


class MetroSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary response for Metro."""

    connector: str = Field(default="metro", description="Connector name.")
    checks: dict[str, MetroSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe verdicts.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache counters.")


# END_BLOCK_OUTPUT_MODELS
