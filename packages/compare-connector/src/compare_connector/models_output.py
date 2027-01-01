"""Typed responses for cross-marketplace comparison.

The schema is built around one honesty requirement: a comparison that silently
omits a marketplace is worse than one that says it failed. Hence per-source
outcomes alongside the merged offer list, and a ``complete`` flag the caller can
check before drawing conclusions.
"""
# START_MODULE_CONTRACT
# PURPOSE: Describe comparison offers, everyday-price ranking and per-source outcomes.
# SCOPE: Additive typed outputs; preserve native conditional prices without ranking them;
#        describe comparison sources from the registry without changing field types or behavior.
# DEPENDS: Pydantic; compare_connector.identity; mcp_core.sources.
# LINKS: M-COMPARE; M-COMPARE-CUSTOMS; M-COMPARE-UNIT-PRICE; M-SOURCES; R-COMPARE-CONDITIONAL-PRICE; R-COMPARE-VARIANT-IDENTITY; R-COMPARE-HARDWARE-VARIANTS;
#        R-COMPARE-LANDED-DUTY; R-COMPARE-UNIT-PRICE; R-OZON-CUSTOMS-DUTY; R-COMPARE-DEEP-TRAPS; R-NO-FABRICATION; R-TOOL-SCHEMA;
#        R-CDP-HOST-PAUSE; R-CHALLENGE-ACTION; R-COMPARE-SOURCE-SELECTION.descriptions; R-COMPARE-IMAGE-URL; R-COMPARE-PRICE-CONTEXT.
#        M-COMPARE-FRESHNESS; R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.compatibility.
#        R-OFFER-FRESHNESS.verification; R-COMPARE-BASKET.lines; R-COMPARE-BASKET.freshness; R-COMPARE-BASKET.delivery.
#        M-COMPARE-ISOLATION; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation; R-TRACING.stages.
# KEYWORDS: native pack evidence, conflicting labels, order increment, listing ceiling.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SaleTerms: Retain rejected pack sizes, tiers and stock evidence; a listing ceiling is not a confirmed count.
# OfferFreshness: Separate payload receipt, source times, cache age, card confirmations and private pickup restrictions.
# MarketOffer: Carry everyday/native prices and optional source price kind.
# SourceOutcome: Report source diagnostics and keep dispatch and cooldown bookkeeping private.
# CompareResponse: Return eligible winners, the ranked offers (whole offers cut past 40,000 characters) and warnings.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from mcp_core.grocery_location import LocationEvidence
from mcp_core.sources import COMPARE_SOURCE_NAMES
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from compare_connector.checkout_context import ShelfReport
from compare_connector.identity import OfferEvidence, ProductIdentity
from compare_connector.promotion_rules import OfferPromotion


# START_BLOCK_OUTPUT_MODELS
@dataclass(frozen=True, slots=True)
class SaleTerms:
    """Native pack evidence and basket terms, not an alternative price for ranking offers."""

    basis: Literal["pack", "weight_step", "weighed_pack"] = "pack"
    step_kg: float | None = None  # for weight_step the price is per kg; for weighed_pack it is per step
    weight_g: float | None = None
    volume_ml: float | None = None
    category: str = ""
    available: float | None = None  # native stock / order limit, in the same units as stock_step
    stock_step: float | None = 1  # how many native stock units one sale unit consumes
    online_tiers: tuple[tuple[float, float], ...] = ()  # (minimum packs, per-pack RUB)
    listing_limit: float | None = None  # native ceiling retained only when the card did not confirm a count
    ambiguous_pack: bool = False  # A rejected size must not be recovered from the title alone.

    @property
    def stock_bound(self) -> float | None:
        """For rejecting excess demand only. Only available can support a quantity or discount."""
        return self.available if self.available is not None else self.listing_limit


DataOrigin = Literal["search_result", "product_card", "api", "browser", "cache", "unknown"]
FreshnessStatus = Literal["fresh", "stale", "unknown", "expired"]
VerificationStatus = Literal["search_only", "card_verified", "verification_failed", "verification_mismatch", "unknown"]


class OfferFreshness(BaseModel):
    """Evidence for the quoted values, distinct from the time a source answered compare."""

    data_origin: DataOrigin = Field(
        default="unknown", description="Where the quoted data came from, including TTL reuse."
    )
    fetched_at: AwareDatetime | None = Field(
        default=None, description="When the app obtained this payload, not when a cached copy was returned."
    )
    source_observed_at: AwareDatetime | None = Field(
        default=None, description="Shop-reported observation time only; null when the shop supplies no clock."
    )
    cache_hit: bool | None = Field(default=None, description="True for reuse, false for a live read, null if unknown.")
    cache_age_s: float | None = Field(
        default=None, ge=0, allow_inf_nan=False, strict=True, description="Seconds in the connector cache at lookup."
    )
    cache_expires_at: AwareDatetime | None = Field(
        default=None, description="Deadline for reusing the local entry, not an expiry of the offer."
    )
    offer_expires_at: AwareDatetime | None = Field(
        default=None, description="Explicit end of the quoted offer or promotion according to the shop."
    )
    price_observed_at: AwareDatetime | None = Field(
        default=None, description="Separate shop timestamp for the price, when supplied."
    )
    stock_observed_at: AwareDatetime | None = Field(
        default=None, description="Separate shop timestamp for availability, when supplied."
    )
    stock_fetched_at: AwareDatetime | None = Field(
        default=None, description="App receipt of the stock data when it came from a different read than the price."
    )
    price_cache_age_s: float | None = Field(
        default=None, ge=0, allow_inf_nan=False, strict=True, description="Separate cache age of the price in seconds."
    )
    stock_cache_age_s: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        strict=True,
        description="Separate cache age of availability in seconds.",
    )
    shared_observation: bool = Field(
        default=False, description="Price and stock share one age estimate rather than separate observations."
    )
    status: FreshnessStatus = Field(
        default="unknown", description="Overall age assessment under the requested policy, not a promise of stock."
    )
    price_status: FreshnessStatus = Field(default="unknown", description="Age of the quoted price against the limit.")
    stock_status: FreshnessStatus = Field(default="unknown", description="Age of the available stock evidence, if any.")
    verification_status: VerificationStatus = Field(
        default="unknown", description="Search-only evidence or result of checking this offer against its card."
    )
    verified_at: AwareDatetime | None = Field(
        default=None, description="Time of the last successful card check; a failed attempt does not advance it."
    )
    price_verified: bool = Field(default=False, description="A fresh card confirmed this exact everyday RUB amount.")
    stock_verified: bool = Field(default=False, description="A fresh card explicitly confirmed availability.")
    identity_verified: bool = Field(
        default=False, description="Exact product and variant match, not just similar text."
    )
    card_in_stock: bool | None = Field(
        default=None,
        description="Availability explicitly reported by the checked card, independent of search in_stock.",
    )
    warnings: list[str] = Field(
        default_factory=list, description="Limitations on using this quote for a recommendation."
    )
    # The matched card can restrict the method without confirming stock. Never infer delivery from its absence.
    _card_pickup_only: bool | None = PrivateAttr(default=None)

    @field_validator(
        "fetched_at",
        "source_observed_at",
        "cache_expires_at",
        "offer_expires_at",
        "price_observed_at",
        "stock_observed_at",
        "stock_fetched_at",
        "verified_at",
        mode="before",
    )
    @classmethod
    def _explicit_clock(cls, value: object) -> object:
        """Do not turn a number of unspecified units into an observation timestamp."""
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        if value is not None and not isinstance(value, datetime):
            raise ValueError("A timestamp must include its date, time and time zone")
        return value


class MarketOffer(BaseModel):
    """One offer, normalised across marketplaces so prices are comparable."""

    source: str = Field(default="", description=f"Marketplace the offer came from ({COMPARE_SOURCE_NAMES}).")
    store_key: str = Field(default="", description="Shop or stock node reported within this source; empty if unknown.")
    promotions: tuple[OfferPromotion, ...] = Field(default=(), exclude=True, repr=False)
    # Native delivery evidence survives annotation; a display suffix is not a purchase predicate.
    is_rental: bool = Field(default=False, exclude=True, repr=False)
    # A card may attest the everyday price without confirming the old tier or conditional terms.
    unconfirmed_sale_terms: bool = Field(default=False, exclude=True, repr=False)
    sale_terms: SaleTerms = Field(default_factory=SaleTerms, exclude=True, repr=False)
    product_id: str = Field(default="", description="Marketplace-native product id, for a follow-up card lookup.")
    variant_id: str = Field(default="", description="Sellable variant/SKU id when the source exposes one separately.")
    title: str = Field(default="", description="Product title as the marketplace names it.")
    brand: str = Field(default="", description="Brand name, when reported.")
    seller: str = Field(default="", description="Seller/shop name, when reported.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Everyday price in roubles — the only basis for ranking. None when absent, never 0, "
            "and always None for a marketplace that quotes in another currency."
        ),
    )
    price_kind: str | None = Field(
        default=None,
        description=(
            "Kind of price_native: 'regular', 'wallet', 'subscription', or another source-reported condition. "
            "None when unreported. Conditional amounts never rank; price_rub stays None without an everyday price."
        ),
    )
    currency: str = Field(
        default="rub",
        description="Currency of price_native, lowercase ISO code. Only 'rub' offers enter the ranking.",
    )
    price_native: float | None = Field(
        default=None,
        description=(
            "Price as the marketplace quotes it, in `currency`. Mirrors an available everyday price_rub; "
            "also preserves conditional-only amounts when price_rub is None. For Taobao it carries the yuan price."
        ),
    )
    price_with_subscription_rub: float | None = Field(
        default=None,
        description=(
            "Lower conditional price on Yandex Market: paying with Yandex Pay (earlier Yandex Plus). "
            "Excluded from ranking, since not every buyer gets it."
        ),
    )
    customs_duty_rub: float | None = Field(
        default=None,
        description="RF cross-border customs duty in roubles (0.0 below threshold); None when domestic or unestimated.",
    )
    landed_price_rub: float | None = Field(
        default=None,
        description="Total estimated price in roubles including customs_duty_rub; None when domestic or unestimated.",
    )
    customs_regime: str | None = Field(
        default=None,
        description="Duty source/rule ('ozon_estimate', 'rf_pre_2027', or 'rf_2027_vat22'); None when absent.",
    )
    unit_price_rub: float | None = Field(
        default=None,
        description="Everyday price per canonical unit (kg, l, or pcs) in roubles; None when quantity or price is absent.",
    )
    unit_price_unit: str | None = Field(
        default=None,
        description="Canonical unit for unit_price_rub and package_quantity ('kg', 'l', or 'pcs'); None when absent.",
    )
    package_quantity: float | None = Field(
        default=None,
        description="Explicit package quantity extracted from the title, in unit_price_unit; None when absent.",
    )
    rating: float | None = Field(default=None, description="Average rating, 1..5, when reported.")
    rating_count: int | None = Field(default=None, description="Number of ratings or reviews behind that average.")
    in_stock: bool | None = Field(default=None, description="Stock status, when the marketplace reports it.")
    url: str = Field(default="", description="Direct product URL.")
    image_url: str = Field(
        default="",
        description="Product image URL from the existing search data; empty when unknown, signed or expiring. No image fetch.",
    )
    identity: ProductIdentity = Field(
        default_factory=ProductIdentity,
        description="Manufacturer and variant identity evidence; empty means identity is unknown.",
    )
    evidence: OfferEvidence | None = Field(
        default=None,
        description="Optional provenance for the native offer and its identity evidence.",
    )
    freshness: OfferFreshness | None = Field(
        default=None, description="Age, origin and card checks for this offer; null when not collected."
    )

    @field_validator(
        "price_rub",
        "price_native",
        "price_with_subscription_rub",
        "landed_price_rub",
        "unit_price_rub",
        "package_quantity",
        mode="before",
    )
    @classmethod
    def _positive_finite_price(cls, value: object) -> object:
        """R-NO-FABRICATION: non-positive, boolean and non-finite amounts normalize to None."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                num = float(value)
            except OverflowError:
                return None
            return num if math.isfinite(num) and num > 0 else None
        return value

    @field_validator("unit_price_unit", mode="before")
    @classmethod
    def _valid_unit_price_unit(cls, value: object) -> str | None:
        """R-COMPARE-UNIT-PRICE: admit only canonical 'kg', 'l' or 'pcs' unit labels."""
        if isinstance(value, str) and value in {"kg", "l", "pcs"}:
            return value
        return None

    @field_validator("customs_duty_rub", mode="before")
    @classmethod
    def _non_negative_finite_duty(cls, value: object) -> object:
        """R-COMPARE-LANDED-DUTY: 0.0 is valid below the duty-free threshold; negative/non-finite/bool become None."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                num = float(value)
            except OverflowError:
                return None
            return num if math.isfinite(num) and num >= 0 else None
        return value

    @field_validator("image_url", mode="before")
    @classmethod
    def _search_image_url(cls, value: object) -> str:
        """R-COMPARE-IMAGE-URL: preserve unsigned HTTP(S) URLs; never resolve a relative path."""
        if not isinstance(value, str) or not value or re.search(r"[\s\\]", value):
            return ""
        url = "https:" + value if value.startswith("//") else value
        try:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
                return ""
            if any(
                re.search(r"sig|token|expir|^(?:exp|auth|policy|credential|key-pair-id)$", key, re.IGNORECASE)
                for key, _ in parse_qsl(parts.query, keep_blank_values=True)
            ):
                return ""
        except ValueError:
            return ""
        return url

    @model_validator(mode="after")
    def _mirror_rouble_price_into_native(self) -> MarketOffer:
        """Mirror everyday RUB prices only when no explicit native price is supplied.

        Conditional-only quotes supplied by an adapter remain in price_native
        without inventing an everyday price_rub.
        """
        if self.price_native is None and self.currency == "rub":
            self.price_native = self.price_rub
        return self


class SourceOutcome(BaseModel):
    """What happened when one marketplace was queried.

    Reported for every source, successful or not — that is what lets a caller
    tell "cheapest overall" from "cheapest among the two that answered".
    """

    source: str = Field(default="", description="Marketplace name.")
    location: LocationEvidence | None = Field(
        default=None, description="Observed grocery store context, not a delivery promise."
    )
    status: str = Field(
        default="",
        description="ok, blocked (anti-bot or rate limit), timeout, error, unhealthy, or not_installed.",
    )
    detail: str = Field(default="", description="Human-readable outcome detail; the error text when it failed.")
    warnings: list[str] = Field(
        default_factory=list, description="Native diagnostics; successful access can still return degraded data."
    )
    offers_returned: int = Field(default=0, description="How many offers this marketplace contributed.")
    elapsed_ms: int = Field(default=0, description="Round-trip time for this marketplace, in milliseconds.")
    observed_at: str = Field(
        default="", description="ISO-8601 UTC time with Z when compare received the source answer; empty if no answer."
    )
    region: str = Field(default="", description="Native search's region or location id; empty when unknown.")
    error_code: str | None = Field(default=None, description="Structured connector error code, if known.")
    retryable: bool = Field(
        default=False, description="Retry may succeed; user action must be completed first if required."
    )
    retry_after_s: float | None = Field(
        default=None, description="Seconds to wait before retrying, when the source reports a pause."
    )
    retryable_now: bool | None = Field(
        default=None, description="False when a plain retry now cannot work; None when unreported."
    )
    retry_when: str | None = Field(default=None, description="When to call again, e.g. after_user_confirmation.")
    user_action: str | None = Field(default=None, description="Human step that unblocks this source, when named.")
    requires_user_action: bool = Field(
        default=False, description="Pause retries for this source until browser action completes."
    )
    challenge_type: str | None = Field(default=None, description="captcha, login, or login_or_captcha when known.")
    handoff_expires_at: str | None = Field(
        default=None,
        description="UTC expiry when the challenged tab is retained; repeat the same request after action.",
    )
    handoff_id: str | None = Field(
        default=None, description="Opaque same-session handle for an optional browser snapshot."
    )
    # A location annotation or queued reply may copy this receipt before gather sees it.
    _dispatch_skipped: bool = PrivateAttr(default=False)
    _cooldown_recorded: bool = PrivateAttr(default=False)


class CompareResponse(BaseModel):
    """A ranked cross-marketplace price comparison with per-source provenance."""

    query: str = Field(default="", description="The query that was priced.")
    sources_queried: list[str] = Field(default_factory=list, description="Marketplaces that were attempted.")
    sources_ok: list[str] = Field(default_factory=list, description="Marketplaces that answered successfully.")
    complete: bool = Field(
        default=False,
        description="True only when every queried marketplace answered. False means the ranking is partial.",
    )
    total_offers: int = Field(default=0, description="Total offers across all marketplaces.")
    cheapest: MarketOffer | None = Field(
        default=None,
        description="Lowest everyday price found. None when no marketplace returned a price.",
    )
    cheapest_comparable: MarketOffer | None = Field(
        default=None,
        description=(
            "Lowest everyday price among offers whose titles do not name an accessory, a used/display "
            "condition, or a storage/memory size contradicting the size the query states. "
            "Use this for a like-for-like recommendation; cheapest retains the raw lowest listing."
        ),
    )
    price_spread_rub: float | None = Field(
        default=None,
        description="Difference between the highest and lowest everyday price — how much the choice is worth.",
    )
    offers: list[MarketOffer] = Field(
        default_factory=list,
        description=(
            "Offers, cheapest first; offers without a price at the end. An answer over 40,000 characters "
            "leaves whole offers out from the end: total_offers keeps the full count and a warning says how many."
        ),
    )
    source_outcomes: list[SourceOutcome] = Field(
        default_factory=list,
        description="Per-marketplace outcome, including failures — read this before trusting the ranking.",
    )
    warnings: list[str] = Field(default_factory=list, description="Connector-level warnings (partial data, no prices).")
    personalized: ShelfReport | None = Field(
        default=None, description="Optional buyer scenario; compare with everyday winners above."
    )
    server_version: str = Field(default="", description="Connector version.")

    _compact_receipts: bool = PrivateAttr(default=False)

    def compact_receipts(self) -> CompareResponse:
        """A wire view of this result. Preserve the original, including both independent winner copies."""
        view = self.model_copy()
        view._compact_receipts = True
        return view

    # Leave the return type inferred by the model, so the serialization schema still describes CompareResponse.
    @model_serializer(mode="wrap", when_used="json")
    def _wire_view(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if self._compact_receipts:
            for row in [*data.get("offers", []), data.get("cheapest"), data.get("cheapest_comparable")]:
                if isinstance(row, dict) and isinstance(evidence := row.get("freshness"), dict):
                    # Null optional measurements round-trip to their None defaults. Zero and false are facts.
                    row["freshness"] = {key: value for key, value in evidence.items() if value is not None}
        return data


# END_BLOCK_OUTPUT_MODELS
