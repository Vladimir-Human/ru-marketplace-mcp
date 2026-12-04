"""Typed responses for the Chitai-gorod (chitai-gorod.ru) connector.

Every field carries a semantic description so an LLM agent can tell regular
online prices from struck-through promo prices, brick-and-mortar reserve
prices, and loyalty bonuses. Missing or unavailable prices are always ``None``
— never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Pydantic output models for Chitai-gorod search, card, and selfcheck responses.
# SCOPE: Public wire schemas with shared marketplace discount wording, book identifiers, and zero personal-data fields.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic; stdlib typing.
# LINKS: M-CHITAIGOROD; M-SOURCES; R-CHITAIGOROD-CONNECTOR; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Validation metadata with explicit in-process TTL cache flag.
# ChitaigorodSpec: One normalized bibliographic or product characteristic row (label, value).
# ChitaigorodProduct: Normalized catalog item returned by chitaigorod_search.
# ChitaigorodSearchResponse: Paginated search response envelope.
# ChitaigorodCardResponse: Detailed product card with ISBN, authors, publisher, binding, stock, and prices.
# ChitaigorodSelfcheckEntry/ChitaigorodSelfcheckResponse: Tri-state drift canary output models.
# END_MODULE_MAP

from __future__ import annotations

from typing import Any

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Diagnostics for one Chitai-gorod response, including whether it came from the TTL cache."""

    cached: bool = Field(default=False, description="Whether this response was served from the in-process TTL cache.")


class ChitaigorodSpec(BaseModel):
    """One normalized bibliographic or physical specification row from a Chitai-gorod product card."""

    label: str = Field(default="", description="Characteristic label (e.g. 'Тип обложки', 'Кол-во стр.', 'ISBN').")
    value: str = Field(default="", description="Normalized characteristic value.")


class ChitaigorodProduct(BaseModel):
    """One Chitai-gorod catalog item as returned by ``chitaigorod_search``."""

    product_id: str = Field(
        default="", description="Numeric Chitai-gorod product id — pass with or without slug to chitaigorod_card."
    )
    slug: str = Field(default="", description="Canonical product slug ending with -<id> (from upstream url).")
    title: str = Field(default="", description="Book or product title.")
    authors: list[str] = Field(
        default_factory=list,
        description="Author full names listed by Chitai-gorod, in upstream order.",
    )
    publisher: str = Field(default="", description="Publisher name (e.g. 'АСТ', 'Эксмо'), when listed.")
    series: str = Field(default="", description="Publisher series title, when listed.")
    binding: str = Field(default="", description="Cover/binding type (e.g. 'Мягкий переплёт', 'Твёрдый переплёт').")
    pages: int | None = Field(default=None, description="Page count when reported as a positive integer; else None.")
    year_publishing: int | None = Field(
        default=None,
        description="Publication year when reported as a valid year; 0 or absent upstream becomes None.",
    )
    is_book: bool | None = Field(default=None, description="True when upstream flags the item as a book.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular single-unit ruble price for an available item (excluding bonus-card deductions). "
            "None when out of stock (e.g. status='canSubscribe') or absent — never 0."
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
    availability_status: str = Field(
        default="",
        description="Upstream availability status: 'canBuy', 'preOrder', 'offline' (in-store only), or 'canSubscribe' (OOS).",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when buyable online/preorder or in offline stores, False when out of stock, None if unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream status is 'preOrder'.")
    offline_only: bool = Field(
        default=False,
        description="True when unavailable for online shipping (status='offline') and sold in brick-and-mortar shops only.",
    )
    stock_quantity: int | None = Field(
        default=None,
        description="Online warehouse quantity reported upstream when available; None when absent.",
    )
    rating: float | None = Field(
        default=None,
        description="Average reader rating on the 1..5 scale; None when unrated (0 votes) or absent.",
    )
    review_count: int | None = Field(
        default=None,
        description="Number of written reviews reported upstream; 0 means zero reviews, None means absent.",
    )
    vote_count: int | None = Field(
        default=None,
        description="Number of star-rating votes reported upstream (usually larger than review_count).",
    )
    category_path: list[str] = Field(default_factory=list, description="Catalog category chain from root to leaf.")
    url: str = Field(default="", description="Canonical product page URL on https://www.chitai-gorod.ru.")
    image: str = Field(default="", description="Primary cover image URL on https://content.img-gorod.ru.")


class ChitaigorodSearchResponse(BaseModel):
    """Paginated search result page from Chitai-gorod's public catalog API."""

    query: str = Field(default="", description="Trimmed search query (title, author, or ISBN) sent to Chitai-gorod.")
    sort: str = Field(
        default="relevance",
        description="Sort order applied: relevance, price_asc, price_desc, or newest.",
    )
    page: int = Field(default=1, description="1-based page number of this result slice.")
    total_available: int | None = Field(
        default=None,
        description="Total matching items reported upstream in pagination.total, when provided.",
    )
    has_next_page: bool = Field(default=False, description="Whether additional pages exist beyond this slice.")
    returned: int = Field(default=0, description="Number of items returned in items.")
    items: list[ChitaigorodProduct] = Field(default_factory=list, description="Items on this page in upstream order.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class ChitaigorodCardResponse(BaseModel):
    """Full product detail from Chitai-gorod's public product JSON endpoint."""

    product_id: str = Field(default="", description="Numeric Chitai-gorod product id.")
    slug: str = Field(default="", description="Canonical product slug ending with -<id>.")
    title: str = Field(default="", description="Book or product title.")
    authors: list[str] = Field(default_factory=list, description="Author full names listed upstream.")
    isbn: list[str] = Field(
        default_factory=list,
        description="ISBN identifier(s) reported upstream; empty when not provided (never fabricated).",
    )
    publisher: str = Field(default="", description="Publisher name, when listed.")
    publisher_brand: str = Field(default="", description="Imprint / publisher brand (e.g. 'Neoclassic'), when listed.")
    series: str = Field(default="", description="Book series title, when listed.")
    binding: str = Field(default="", description="Cover/binding type (e.g. 'Мягкий переплёт').")
    pages: int | None = Field(default=None, description="Page count when reported as a positive integer; else None.")
    year_publishing: int | None = Field(
        default=None,
        description="Publication year when reported as a valid year; 0 or absent upstream becomes None.",
    )
    age_restriction: str = Field(default="", description="Age rating label (e.g. '16+'), when listed.")
    weight_g: int | None = Field(default=None, description="Book weight in grams when reported positively.")
    size: str = Field(default="", description="Physical dimensions string reported upstream (cm).")
    is_book: bool | None = Field(default=None, description="True when upstream flags the item as a book.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Regular single-unit ruble price for an available item (excluding bonus-card deductions). "
            "None when out of stock (status='canSubscribe') or absent — never 0."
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
    bonus_price_rub: float | None = Field(
        default=None,
        description=(
            "Conditional bonus/promo reduced price when upstream sends a positive bonusPrice below price_rub "
            "or when regular price_rub is absent; never replaces price_rub."
        ),
    )
    bonus_points: int | None = Field(
        default=None,
        description="Cashback loyalty bonus points awarded on purchase; never subtracted from price_rub.",
    )
    offline_min_price_rub: float | None = Field(
        default=None,
        description=(
            "Minimum brick-and-mortar retail store reserve price (reserve.minRetailPrice) in the anonymous "
            "session's default Moscow region (upstream card API ignores city query parameters)."
        ),
    )
    offline_shop_count: int | None = Field(
        default=None,
        description=(
            "Number of brick-and-mortar shops with stock for reservation in the anonymous session's default "
            "Moscow region (upstream card API ignores city query parameters)."
        ),
    )
    availability_status: str = Field(
        default="",
        description="Upstream availability status: 'canBuy', 'preOrder', 'offline', or 'canSubscribe'.",
    )
    in_stock: bool | None = Field(
        default=None,
        description="True when buyable online/preorder or in offline stores, False when out of stock, None if unknown.",
    )
    is_preorder: bool = Field(default=False, description="True when upstream status is 'preOrder'.")
    offline_only: bool = Field(
        default=False,
        description="True when sold in brick-and-mortar shops only (status='offline', online availability=0).",
    )
    stock_quantity: int | None = Field(default=None, description="Online warehouse stock count when reported.")
    rating: float | None = Field(
        default=None,
        description="Average reader rating on the 1..5 scale; None when unrated (0 votes) or absent.",
    )
    review_count: int | None = Field(default=None, description="Number of written reviews reported upstream.")
    vote_count: int | None = Field(default=None, description="Number of star-rating votes reported upstream.")
    category_path: list[str] = Field(default_factory=list, description="Catalog breadcrumb titles from root to leaf.")
    description: str = Field(default="", description="Plain-text book annotation/description when present.")
    specs: list[ChitaigorodSpec] = Field(default_factory=list, description="Normalized product characteristics.")
    url: str = Field(default="", description="Canonical product page URL on https://www.chitai-gorod.ru.")
    image: str = Field(default="", description="Primary cover image URL on https://content.img-gorod.ru.")
    meta: MetaOut = Field(default_factory=MetaOut, description="Validation and diagnostic metadata.")


class ChitaigorodSelfcheckEntry(SelfCheckEntryBase):
    """Per-endpoint-family verdict for the Chitai-gorod drift canary."""

    detail: str = Field(default="", description="Summary of what the probe observed.")


class ChitaigorodSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state canary verdict returned by ``chitaigorod_selfcheck``."""

    connector: str = Field(default="chitaigorod", description="Connector name.")
    checks: dict[str, ChitaigorodSelfcheckEntry] = Field(default_factory=dict, description="Per-family probe results.")
    cache_stats: dict[str, Any] = Field(default_factory=dict, description="In-process TTL cache statistics.")


# END_BLOCK_OUTPUT_MODELS
