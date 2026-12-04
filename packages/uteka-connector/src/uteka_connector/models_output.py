"""Typed Pydantic output models for the Uteka (uteka.ru) pharmacy aggregator connector.

Uteka aggregates prices across Russian pharmacy chains. To uphold honest
aggregator price truth:
  - Search rows ALWAYS report ``min_price_rub``..``max_price_rub`` and keep
    ``price_rub=None`` so an aggregator "от X ₽" minimum across pharmacies is
    never disguised as a guaranteed single-pharmacy offer price.
  - On product cards, ``partner_offers`` lists per-chain quotes with
    ``min_price_rub``, ``pharmacy_count``, and ``has_other_prices``. A concrete
    single-pharmacy ``price_rub`` is set ONLY when ``has_other_prices=False``
    and ``pharmacy_count == 1``.
  - Catalog facts only (price, dosage, release form, pack count, active
    substance / MNN, manufacturer, prescription flag, stock) — zero medical
    advice or clinical guidance.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed Uteka search, card, pharmacy-chain offer and selfcheck schemas.
# SCOPE: Honest aggregator vs single-pharmacy price separation; pharmacy pack/dosage catalog facts; zero PII.
# DEPENDS: mcp_core.models, mcp_core.sources; pydantic BaseModel/ConfigDict/Field.
# LINKS: M-UTEKA-MODELS; M-UTEKA; M-MODELS; M-SOURCES; R-NO-FABRICATION; R-MARKETPLACE-PRICE-WORDING; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# UtekaSearchItemOut: One aggregated pharmacy search hit with min/max/avg price range and dosage/pack facts.
# UtekaSearchResponse: Paginated Uteka search results.
# UtekaPartnerOfferOut: One pharmacy chain quote on a product card (range min vs fixed single-pharmacy price).
# UtekaCardResponse: Full product catalog facts plus pharmacy chain price comparison.
# UtekaSelfcheckEntry / UtekaSelfcheckResponse: Tri-state drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """Uteka carries the shared provenance envelope unchanged."""


class UtekaSearchItemOut(BaseModel):
    product_id: str = Field(default="", description="Positive numeric Uteka product id accepted by uteka_card.")
    slug: str = Field(default="", description="Canonical '<alias>-<id>' slug under https://uteka.ru/product/<slug>/.")
    title: str = Field(
        default="", description="Full product title preserving dosage, release form and pack count verbatim."
    )
    dosage: str | None = Field(default=None, description="Stated dosage strength (e.g. '400 мг'); None when absent.")
    release_form: str | None = Field(
        default=None, description="Stated release form (e.g. 'таблетки, покрытые пленочной оболочкой')."
    )
    pack_count: int | None = Field(
        default=None, description="Numeric unit count per pack (e.g. 20) when explicitly stated."
    )
    pack_text: str | None = Field(default=None, description="Pack quantity label as shown (e.g. '20 шт.').")
    active_substance: str | None = Field(
        default=None, description="Active substance (МНН / INN) reported in the catalog entry; None when absent."
    )
    manufacturer: str | None = Field(default=None, description="Manufacturer display string from the catalog.")
    country: str | None = Field(default=None, description="Country of manufacture reported in the catalog.")
    prescription_required: bool | None = Field(
        default=None,
        description="Upstream catalog dispensing flag: True if prescription-only, False if OTC, None if unstated.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Always None on aggregated multi-pharmacy search rows so an aggregator 'от X ₽' minimum is never "
            "disguised as a guaranteed single-pharmacy offer price — inspect uteka_card for chain quotes."
        ),
    )
    min_price_rub: float | None = Field(
        default=None,
        description="Lowest listed price across pharmacies in RUB ('от X ₽' minimum). Missing or OOS is None, never 0.",
    )
    max_price_rub: float | None = Field(
        default=None, description="Highest listed price across pharmacies in RUB; None when absent."
    )
    avg_price_rub: float | None = Field(
        default=None, description="Average listed price across pharmacies in RUB; None when absent."
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Advertised discount percentage — {MARKETPLACE_PRICE_WORDING}.",
    )
    pharmacy_count: int | None = Field(
        default=None, description="Number of pharmacy locations carrying this exact pack in the queried city."
    )
    pharmacy_pickup_count: int | None = Field(
        default=None, description="Number of pharmacy locations offering pickup for this exact pack."
    )
    in_stock: bool | None = Field(
        default=None, description="True when Uteka reports pharmacy availability, False when unavailable, else None."
    )
    rating: float | None = Field(
        default=None, description="Average buyer star rating on a 0..5 scale; None when unrated."
    )
    review_count: int | None = Field(default=None, description="Buyer review count when reported.")
    url: str | None = Field(default=None, description="Canonical https://uteka.ru/product/<slug>/ page URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL when provided.")


class UtekaSearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query sent to Uteka.")
    page: int = Field(default=1, description="1-based result page number.")
    total: int | None = Field(default=None, description="Total matching catalog products reported by Uteka.")
    total_min_price_rub: float | None = Field(
        default=None, description="Lowest price across all matching search results in RUB; None when absent."
    )
    total_max_price_rub: float | None = Field(
        default=None, description="Highest price across all matching search results in RUB; None when absent."
    )
    count: int = Field(default=0, description="Number of items returned in this response.")
    items: list[UtekaSearchItemOut] = Field(
        default_factory=list, description="Matching pharmacy catalog entries with cross-pharmacy price ranges."
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class UtekaPartnerOfferOut(BaseModel):
    partner_id: str = Field(default="", description="Uteka partner pharmacy chain identifier.")
    pharmacy_chain: str = Field(default="", description="Pharmacy chain title (e.g. 'Сердце Столицы', 'Живика').")
    pharmacy_count: int | None = Field(
        default=None, description="Number of branches in this chain currently quoting this pack."
    )
    has_other_prices: bool | None = Field(
        default=None,
        description="True when branches within this chain quote different prices ('от X ₽'); False when uniform.",
    )
    min_price_rub: float | None = Field(
        default=None,
        description="Lowest listed price in RUB within this pharmacy chain ('от X ₽'). Missing is None, never 0.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Concrete single-pharmacy fixed price in RUB — populated ONLY when has_other_prices=False and "
            "pharmacy_count==1; otherwise None because min_price_rub is a chain-wide 'from' minimum."
        ),
    )
    rating: float | None = Field(
        default=None, description="Partner pharmacy chain rating on a 0..5 scale (chain reputation, not product)."
    )


class UtekaCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    product_id: str = Field(default="", description="Resolved positive numeric Uteka product id.")
    slug: str = Field(default="", description="Canonical '<alias>-<id>' slug.")
    title: str = Field(default="", description="Full product title preserving dosage, release form and pack count.")
    dosage: str | None = Field(default=None, description="Stated dosage strength (e.g. '400 мг').")
    release_form: str | None = Field(default=None, description="Stated release form.")
    pack_count: int | None = Field(default=None, description="Numeric unit count per pack (e.g. 20).")
    pack_text: str | None = Field(default=None, description="Pack quantity text (e.g. '20 шт.').")
    pack_type: str | None = Field(default=None, description="Primary packaging type when reported (e.g. blister).")
    active_substance: str | None = Field(default=None, description="Active substance (МНН / INN) from the catalog.")
    manufacturer: str | None = Field(default=None, description="Manufacturer label from the catalog.")
    country: str | None = Field(default=None, description="Country of manufacture.")
    prescription_required: bool | None = Field(
        default=None,
        description="Upstream catalog dispensing flag: True if prescription-only, False if OTC, None if unstated.",
    )
    price_rub: float | None = Field(
        default=None,
        description=(
            "Verified concrete single-pharmacy fixed offer price in RUB (from the cheapest partner offer with "
            "has_other_prices=False and pharmacy_count==1). None when only multi-branch 'от X ₽' ranges exist — "
            "never copies an unverified minimum or 0."
        ),
    )
    concrete_offer_chain: str | None = Field(
        default=None, description="Pharmacy chain backing price_rub when a single-pharmacy fixed offer exists."
    )
    min_price_rub: float | None = Field(
        default=None,
        description="Lowest listed aggregator price across pharmacies in RUB ('от X ₽'). Missing is None, never 0.",
    )
    max_price_rub: float | None = Field(
        default=None, description="Highest listed price across pharmacies in RUB; None when absent."
    )
    avg_price_rub: float | None = Field(
        default=None, description="Average listed price across pharmacies in RUB; None when absent."
    )
    old_price_rub: float | None = Field(
        default=None,
        description=f"Struck-through pre-discount reference price in RUB — {MARKETPLACE_PRICE_WORDING}.",
    )
    discount_percent: int | None = Field(
        default=None,
        description=f"Advertised discount percentage — {MARKETPLACE_PRICE_WORDING}.",
    )
    cheapest_chain: str | None = Field(
        default=None, description="Pharmacy chain reporting the lowest min_price_rub in partner_offers."
    )
    pharmacy_count: int | None = Field(default=None, description="Total pharmacy locations carrying this pack.")
    pharmacy_pickup_count: int | None = Field(default=None, description="Pharmacy locations offering pickup.")
    in_stock: bool | None = Field(
        default=None, description="True when Uteka reports availability, False when unavailable, else None."
    )
    rating: float | None = Field(default=None, description="Product star rating on a 0..5 scale; None when unrated.")
    review_count: int | None = Field(default=None, description="Total buyer review count.")
    url: str | None = Field(default=None, description="Canonical https://uteka.ru/product/<slug>/ URL.")
    image_url: str | None = Field(default=None, description="Primary product image URL.")
    partner_offers: list[UtekaPartnerOfferOut] = Field(
        default_factory=list,
        description="Per-chain pharmacy quotes sorted by min_price_rub (distinguishing 'от X ₽' ranges from fixed offers).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class UtekaSelfcheckEntry(SelfCheckEntryBase):
    """One Uteka selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class UtekaSelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the Uteka connector."""

    connector: str = Field(default="uteka", description="Connector name.")
    checks: dict[str, UtekaSelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
