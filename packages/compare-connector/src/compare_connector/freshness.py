"""Opt-in age policy for already-ranked offers, without changing their quoted values."""

# START_MODULE_CONTRACT
# PURPOSE: Distinguish receipt clocks and explicit card checks. Report source pauses before the next verification.
# KEYWORDS: source interruption, human confirmation, timed cooldown, Ozon Global, AliExpress, item price, receipt age, sale step.
# SCOPE: One source observation at a time; pure age/eligibility rules and bounded, injected compare_verify_offer calls.
# DEPENDS: mcp_core.grocery_location,offer_context,resilience; compare_connector.decide,grocery_location,grocery_pricing,models_output,source_error,source_meta,unit_price,url_compare;
#          Pydantic; stdlib asyncio,collections.abc,contextlib,contextvars,dataclasses,datetime,functools,math,typing.
# LINKS: M-COMPARE-FRESHNESS; M-COMPARE; M-COMPARE-UNIT-PRICE; M-OFFER-CONTEXT; M-GROCERY-PRICING; R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.policy;
#        M-GROCERY-LOCATION; M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.evidence; R-COMPARE-BASKET.store; R-COMPARE-BASKET.lines; R-COMPARE-BASKET.freshness;
#        R-OFFER-FRESHNESS.verification; R-OFFER-FRESHNESS.compatibility; R-COMPARE-CONDITIONAL-PRICE.verify; R-NO-FABRICATION.
#        R-COMPARE-LANDED-DUTY.aliexpress; R-COMPARE-LANDED-DUTY.ozon; R-COMPARE-BASKET.interruption; R-CHALLENGE-ACTION; R-COMPARE-BASKET.delivery.
#        R-GROCERY-WATCH.coverage; R-GROCERY-WATCH.storage; R-COMPARE-GROCERY-DEALS.coverage.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FreshnessPolicy: Validate policy bounds with no implicit card fan-out.
# assess_freshness: Compute price/stock status without converting response time into a source clock.
# annotate_offers: Attach one observed dispatch to copies, leaving the cached objects untouched.
# recommendable: Additional freshness gate for a preselected candidate, never a replacement ranker.
# _matches_requested_multipack: Require explicit count and total evidence for deal and watch queries.
# _card_pack: Check title, separate pack labels and native fields together for comparison and deals.
# _same_pack: Require the same price basis and native weight step or corroborate the known fixed pack and count.
# _same_eda_rate: Check the ranked per-kg amount independently of the price per sale step.
# _card_quote_rub: Verify the AliExpress or Ozon Global item amount, not its import-inclusive ranking estimate.
# _same_listing: An Eda card must report the store; echoing the requested handle is not evidence.
# _card_evidence: Match amount, identity, variant and store before retaining stock and method evidence separately.
# observe_card_terms / _checked_offer: Bind and recheck hidden qualifications, stock limits and tier schedules.
# CardGate / needs_confirmation / needs_cooldown: Gate one read; distinguish human checks from typed delays.
# observe_card_pauses / _report_card_pause: Deliver typed pauses to this request immediately, without card details.
# _read_card: Decode one card result before releasing the basket shop gate.
# apply_freshness_policy: Keep failed quotes and report source pauses separately from listing mismatches.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Protocol

from mcp_core.grocery_location import GROCERY_CAPABILITIES, current_location, region_slug
from mcp_core.offer_context import CacheObservation, OfferContext, observe_offers
from mcp_core.resilience import coerce_price
from pydantic import BaseModel, ConfigDict, Field

from compare_connector.decide import _ranks_in_rubles
from compare_connector.grocery_location import quoted_eda_place
from compare_connector.grocery_pricing import native_scope, native_weight_terms, rechecked_promotions
from compare_connector.models_output import DataOrigin, FreshnessStatus, MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.source_error import _source_error
from compare_connector.source_meta import CARD_ARG_NAMES
from compare_connector.unit_price import (
    _MULTIPACK_COUNT_FIRST,
    _MULTIPACK_PO,
    _MULTIPACK_UNIT_FIRST,
    _UNIT_MAP,
    UNIT_PRIORITY,
    UnitName,
    _clean_text,
    _scan_quantity_matches,
    extract_quantities,
    quantities_conflict,
    uncertain_pack_size,
)

__all__ = [
    "FreshnessPolicy",
    "OfferFreshness",
    "annotate_offers",
    "apply_freshness_policy",
    "assess_freshness",
    "observe_card_pauses",
    "observe_card_terms",
    "observe_offers",
    "reassess_offers",
    "recommendable",
]


# START_BLOCK_FRESHNESS_POLICY
class FreshnessPolicy(BaseModel):
    """Only an explicit verification request may cause a card read."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_age_s: float = Field(
        default=300.0,
        ge=0,
        allow_inf_nan=False,
        description="Maximum age in seconds, inclusive, for a fresh observation.",
    )
    require_fresh: bool = Field(default=False, description="Recommend only offers within the age limit.")
    verify_before_recommendation: bool = Field(
        default=False,
        description="Re-read candidate cards and require confirmed everyday prices before recommendation.",
    )
    verify_top_n: int = Field(
        default=1, ge=1, le=5, description="Maximum leading candidates to check when card verification is enabled."
    )


def _separate_stock(data: OfferFreshness) -> bool:
    """A price-only card cannot date the stock left over from search, even after a later policy pass."""
    return data.stock_fetched_at is not None or (
        data.card_in_stock is None
        and (
            data.verified_at is not None
            or (data.data_origin == "product_card" and data.verification_status == "verification_failed")
        )
    )


def _stock_clocks(data: OfferFreshness) -> tuple[datetime | None, datetime | None, float | None]:
    if _separate_stock(data):
        return data.stock_fetched_at, data.stock_observed_at, data.stock_cache_age_s
    observed = data.stock_observed_at or data.source_observed_at
    age = data.stock_cache_age_s if data.stock_cache_age_s is not None else data.cache_age_s
    if (data.cache_hit or data.data_origin == "cache") and age is None and observed is None:
        return None, None, None
    return data.fetched_at, observed, age


def _age_status(
    data: OfferFreshness, policy: FreshnessPolicy, now: datetime, *, stock: bool = False
) -> FreshnessStatus:
    # Use the oldest applicable evidence: a recent download cannot rejuvenate
    # an explicitly older quote. Only a field-specific clock supersedes its shared counterpart.
    cached = (data.cache_hit is True or data.data_origin == "cache") and not (stock and _separate_stock(data))
    if cached and data.cache_expires_at is not None and data.cache_expires_at <= now:
        return "stale"
    if stock:
        fetched_at, observed_at, cache_age_s = _stock_clocks(data)
    else:
        fetched_at = data.fetched_at
        observed_at = data.price_observed_at or data.source_observed_at
        cache_age_s = data.price_cache_age_s if data.price_cache_age_s is not None else data.cache_age_s
    ages = [(now - stamp).total_seconds() for stamp in (observed_at, fetched_at) if stamp is not None]
    if cache_age_s is not None:
        ages.append(cache_age_s)
    if any(seconds > policy.max_age_s for seconds in ages):
        return "stale"
    if not ages or any(seconds < 0 for seconds in ages):
        return "unknown"
    if cached and cache_age_s is None and observed_at is None:
        return "unknown"  # A recent response alone does not date a cached payload.
    return "fresh"


def _limitations(data: OfferFreshness, policy: FreshnessPolicy) -> list[str]:
    warnings: list[str] = []
    if data.status == "expired":
        warnings.append("offer_expired")
    if data.price_status in ("stale", "unknown"):
        warnings.append(f"price_{data.price_status}")
    if data.stock_status == "stale":
        warnings.append("stock_stale")
    if data.verification_status in ("verification_failed", "verification_mismatch"):
        warnings.append(data.verification_status)
    elif data.verification_status == "card_verified":
        if not data.identity_verified:
            warnings.append("identity_unverified")
        if not data.stock_verified:
            warnings.append("stock_unavailable" if data.card_in_stock is False else "stock_unverified")
    elif policy.verify_before_recommendation:
        warnings.append("card_unverified")
    return warnings


# START_CONTRACT: assess_freshness
# PURPOSE: Evaluate a snapshot at one instant. Missing clocks never become the response timestamp.
# INPUTS: The original quote, policy and an optional timezone-aware evaluation time.
# OUTPUTS: New evidence with independent price, availability and overall status and bounded local warnings.
# SIDE_EFFECTS: None; uses UTC now when no evaluation time is supplied.
# END_CONTRACT: assess_freshness
def assess_freshness(offer: MarketOffer, policy: FreshnessPolicy, *, now: datetime | None = None) -> OfferFreshness:
    moment = now or datetime.now(UTC)
    data = offer.freshness or OfferFreshness()
    checked = data.verification_status == "card_verified"
    failed = data.verification_status in ("verification_failed", "verification_mismatch")
    has_price = offer.price_rub is not None or offer.price_native is not None
    has_stock = data.card_in_stock is not None or offer.in_stock is not None
    price: FreshnessStatus = "unknown"
    stock: FreshnessStatus = "unknown"
    if data.offer_expires_at is not None and data.offer_expires_at <= moment:
        price = "expired"
    elif has_price:
        price = _age_status(data, policy, moment)
    if has_stock:
        stock = _age_status(data, policy, moment, stock=True)
    if failed:
        # Retain stale/expired evidence, but do not advertise a failed re-read as current.
        if price == "fresh":
            price = "unknown"
        if stock == "fresh" and data.card_in_stock is None:
            stock = "unknown"
    overall = price
    if price != "expired" and stock == "stale":
        overall = "stale"
    elif price == "fresh" and has_stock and stock == "unknown":
        overall = "unknown"
    separate = (
        data.price_observed_at,
        data.stock_observed_at,
        data.price_cache_age_s,
        data.stock_cache_age_s,
        data.stock_fetched_at,
    )
    shared = (data.fetched_at, data.source_observed_at, data.cache_age_s)
    recent = data.verified_at is not None and 0 <= (moment - data.verified_at).total_seconds() <= policy.max_age_s
    result = data.model_copy(
        update={
            "status": overall,
            "price_status": price,
            "stock_status": stock,
            "shared_observation": has_price
            and has_stock
            and not _separate_stock(data)
            and all(v is None for v in separate)
            and any(v is not None for v in shared),
            "price_verified": checked and recent and data.price_verified and price == "fresh",
            "stock_verified": data.stock_verified and data.card_in_stock is True and stock == "fresh",
            "identity_verified": (checked or failed) and data.identity_verified,
        }
    )
    result.warnings = _limitations(result, policy)
    if offer.unconfirmed_sale_terms:
        result.warnings.append("sale_terms_unverified")
    return result


def _assessed(offer: MarketOffer, policy: FreshnessPolicy, moment: datetime) -> MarketOffer:
    return offer.model_copy(update={"freshness": assess_freshness(offer, policy, now=moment)})


def reassess_offers(offers: list[MarketOffer], policy: FreshnessPolicy) -> list[MarketOffer]:
    """Use one post-I/O instant without requesting or discarding a card check."""
    moment = datetime.now(UTC)
    return [_assessed(row, policy, moment) for row in offers]


def annotate_offers(
    offers: list[MarketOffer],
    observations: OfferContext,
    policy: FreshnessPolicy | None,
    *,
    native_cached: bool | None = None,
    origin: DataOrigin = "search_result",
    now: datetime | None = None,
) -> list[MarketOffer]:
    """Attach a completed source scope, not SourceOutcome.observed_at, to the returned offers."""
    if policy is None:
        return offers
    receipt = observations.observation
    if receipt is None or (native_cached is True and receipt.cache_hit is not True):
        # Only an explicit uncached response justifies using the dispatch receipt.
        receipt = CacheObservation(native_cached, observations.finished_at if native_cached is False else None)
    moment = now or datetime.now(UTC)
    result = []
    for offer in offers:
        info = offer.freshness or OfferFreshness()
        route = origin if info.data_origin == "unknown" else info.data_origin
        if route == "search_result" and offer.source in ("ozon", "compday") and _ranks_in_rubles(offer):
            # Their adapters get the only rankable everyday amount from one card,
            # not a tile. That is still not a compare_verify_offer confirmation.
            route = "product_card"
        hit = receipt.cache_hit if receipt.cache_hit is not None else info.cache_hit
        if info.cache_hit is True or route == "cache":
            hit = True
        ages = (info.cache_age_s, receipt.cache_age_s)
        evidence = info.model_copy(
            update={
                "data_origin": "cache" if hit else route,
                "fetched_at": info.fetched_at or receipt.fetched_at,
                "cache_hit": hit,
                "cache_age_s": max((age for age in ages if age is not None), default=None),
                "cache_expires_at": info.cache_expires_at or receipt.cache_expires_at,
                "verification_status": "search_only" if route == "search_result" else info.verification_status,
            }
        )
        result.append(_assessed(offer.model_copy(update={"freshness": evidence}), policy, moment))
    return result


def recommendable(offer: MarketOffer, policy: FreshnessPolicy | None, *, require_stock: bool = False) -> bool:
    """Extra gate on assessed, ranked candidates. Never filter a legacy call with no policy."""
    if policy is None:
        return True
    data = offer.freshness or OfferFreshness()
    if not _ranks_in_rubles(offer) or offer.in_stock is False or data.card_in_stock is False:
        return False
    if data.status == "expired" or data.verification_status in ("verification_failed", "verification_mismatch"):
        return False
    if policy.require_fresh and data.status != "fresh":
        return False
    if policy.verify_before_recommendation:
        if data.verification_status != "card_verified" or not data.price_verified or data.price_status != "fresh":
            return False
        return not require_stock or data.stock_verified
    return not require_stock or (offer.in_stock is True and (not policy.require_fresh or data.stock_status == "fresh"))


# END_BLOCK_FRESHNESS_POLICY


# START_BLOCK_CARD_VERIFICATION
VerifyOffer = Callable[..., Awaitable[dict[str, Any]]]
_CardReply = tuple[SourceOutcome, dict[str, Any] | None]


class CardGate(Protocol):
    """A card read uses the caller’s source gate, without importing the basket runner."""

    async def __call__(self, name: str, run: Callable[[], Awaitable[_CardReply]], *, skipped: None) -> _CardReply: ...


def needs_confirmation(outcome: SourceOutcome) -> bool:
    return outcome.requires_user_action or outcome.error_code == "challenge_required"


def needs_cooldown(outcome: SourceOutcome) -> bool:
    return outcome.error_code == "rate_limited" or (outcome.retryable and (outcome.retry_after_s or 0) > 0)


_PAUSE_OBSERVER: ContextVar[Callable[[SourceOutcome], None] | None] = ContextVar("card_pause_observer", default=None)


@contextmanager
def observe_card_pauses(observer: Callable[[SourceOutcome], None]) -> Iterator[None]:
    """A watch must record a refusal even if the comparison is cancelled during the next card."""
    token = _PAUSE_OBSERVER.set(observer)
    try:
        yield
    finally:
        _PAUSE_OBSERVER.reset(token)


def _report_card_pause(outcome: SourceOutcome, interruptions: dict[str, SourceOutcome] | None) -> None:
    if needs_confirmation(outcome):
        detail = "card verification paused for user confirmation"
    elif needs_cooldown(outcome):
        detail = "card verification paused by the source"
    else:
        return  # A failed lookup alone is not a source-wide retry instruction.
    pause = outcome.model_copy(update={"detail": detail})
    if interruptions is not None:
        interruptions[pause.source] = pause
    if (observer := _PAUSE_OBSERVER.get()) is not None:
        observer(pause)


_ROLE_FIELDS = (
    "product_id",
    "store_id",
    "place_slug",
    "price_rub",
    "card_price_rub",
    "wholesale_price_rub",
    "wholesale_min_qty",
)


@dataclass(slots=True, repr=False)
class _CardTerms:
    """Native price terms and stock node bound to one returned card, never a search result or subsequent request."""

    role: str | None = None
    key: tuple[object, ...] = ()
    node_field: str = ""
    quoted_node: object = None

    def project(self, source: str, record: dict[str, Any]) -> dict[str, Any]:
        """Keep native fields private and only with the exact object that produced the evidence."""
        if not self.node_field:
            return record
        matches = self.key == (source, *(record.get(k) for k in _ROLE_FIELDS))
        return {**record, self.node_field: self.quoted_node if matches else None}

    def scope(self, source: str, record: Mapping[str, Any]) -> str | None:
        if source not in ("lenta", "globus"):
            return None
        if not self.role or self.key != (source, *(record.get(k) for k in _ROLE_FIELDS)):
            return "unknown"
        if self.role == "quantity" and record.get("card_price_rub") is not None:
            return "unknown"
        if self.role == "card" and record.get("wholesale_price_rub") is not None:
            return "unknown"
        return self.role


_CURRENT_CARD: ContextVar[_CardTerms | None] = ContextVar("verification_card_terms", default=None)


async def grocery_card(name: str, product_id_or_url: str) -> tuple[dict[str, Any], str]:
    """Expose a returned stock node to the label advisor, never as a new public card field."""
    from compare_connector.server import _call_card_tool

    terms = _CardTerms()
    token = _CURRENT_CARD.set(terms)
    try:
        card, numeric = await _call_card_tool(name, product_id_or_url)
        return terms.project(name, card), numeric
    finally:
        _CURRENT_CARD.reset(token)


def observe_card_terms(name: str, result: object) -> None:
    """Called before serialization discards the native condition. Retain no payload or buyer fields."""
    current = _CURRENT_CARD.get()
    if current is None:
        return
    if name in ("auchan", "metro", "magnit", "yandex_eda"):
        field = {"magnit": "quoted_store_code", "yandex_eda": "quoted_place_slug"}.get(name, "quoted_store_id")
        if current.node_field:
            current.quoted_node = None  # Two native records cannot prove which branch supplied the quote.
        elif field in getattr(result, "model_fields_set", ()):
            current.node_field = field
            current.quoted_node = getattr(result, field, None)
            current.key = (name, *(getattr(result, k, None) for k in _ROLE_FIELDS))
        return
    if name not in ("lenta", "globus"):
        return
    if current.role is not None:
        current.role = "unknown"  # Ambiguous: more than one result in a single verification.
        return
    current.role = native_scope(name, result) or "unknown"
    current.key = (name, *(getattr(result, k, None) for k in _ROLE_FIELDS))


# These are the same source-native units as the listing adapter’s stock_step. A true
# in_stock bit does not establish a count; in particular Eda has a separate is_available.
_COUNT_FIELD = {
    "globus": "stock_max",
    "magnit": "quantity",
    "lenta": "quantity",
    "metro": "stock_qty",
    "auchan": "stock_qty",
    "yandex_eda": "in_stock",
    "lavka": "max_order_qty",
}


def _stock_limit(source: str, record: Mapping[str, Any]) -> float | None:
    value = record.get(_COUNT_FIELD.get(source, ""))
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1e12:
        return float(value)
    return None


def _multipack_counts(title: str) -> dict[UnitName, set[int]]:
    """Associate counts only with spans accepted by the canonical quantity parser."""
    title = _clean_text(title)
    counts: dict[UnitName, set[int]] = {}
    for start, end, unit, _ in _scan_quantity_matches(title):
        for pattern in (_MULTIPACK_COUNT_FIRST, _MULTIPACK_PO, _MULTIPACK_UNIT_FIRST):
            if match := pattern.fullmatch(title, start, end):
                counts.setdefault(unit, set()).add(int(match["count"]))
                break
    return counts


def _matches_requested_multipack(query: str, title: str) -> bool:
    """Only an explicit multipack query constrains how the total is split."""
    requested = _multipack_counts(query)
    if not requested:
        return True
    if len(requested) != 1 or requested != _multipack_counts(title):
        return False
    unit, counts = next(iter(requested.items()))
    # Equal totals can hide conflicting counts, and conflicting totals are omitted by extract_quantities.
    total = extract_quantities(query).get(unit)
    return len(counts) == 1 and total is not None and total == extract_quantities(title).get(unit)


def _card_pack(record: Mapping[str, Any]) -> tuple[str, dict[UnitName, float], dict[UnitName, float]] | None:
    """Read the card’s own labels and fixed measures. A parsed endpoint or one part is not a pack."""
    label = ""
    shown: dict[UnitName, float] = {}
    for field in ("title", "weight_text", "package_text"):
        text = record.get(field)
        if text is None or text == "":
            continue
        if not isinstance(text, str) or uncertain_pack_size(text):
            return None
        measures = extract_quantities(text)
        if quantities_conflict(shown, measures):
            return None
        shown.update(measures)
        if text.casefold() not in label.casefold():
            label = f"{label} ({text})" if label else text

    native: dict[UnitName, float] = {}
    for key, token in (("weight_g", "g"), ("volume_ml", "ml"), ("pack_amount", record.get("pack_unit"))):
        value = record.get(key)
        if value is None:
            continue
        if type(value) not in (int, float) or not 0 < value <= 1e12 or token not in ("g", "kg", "ml", "l", "pcs"):
            return None
        unit, scale = _UNIT_MAP[token]
        amount = value * scale
        if unit in native and not math.isclose(native[unit], amount):
            return None
        native[unit] = amount
    return None if quantities_conflict(shown, native) else (label, shown, native)


def _same_pack(offer: MarketOffer, record: Mapping[str, Any]) -> bool | None:
    """Distinguish contrary pack evidence (False) from insufficient proof (None)."""
    if offer.source not in GROCERY_CAPABILITIES:
        return True
    terms = offer.sale_terms
    weighed = native_weight_terms(offer.source, record.get)
    if terms.basis != "pack":
        if weighed is None:
            fixed = (
                record.get("is_weighted") is False
                or record.get("package_type") == "piece"
                or record.get("price_unit") == "per_item"
            )
            return False if fixed else None
        # Equal prices or stock counts cannot supply an absent step on either side.
        if terms.step_kg is None or weighed.step_kg is None:
            return None
        return terms.basis == weighed.basis and terms.step_kg == weighed.step_kg
    if weighed is not None:
        return False

    quoted = extract_quantities(offer.title)
    native_quote: dict[UnitName, float] = {}
    fields: tuple[tuple[UnitName, str, float | None], ...] = (
        ("kg", "weight_g", terms.weight_g),
        ("l", "volume_ml", terms.volume_ml),
    )
    for unit, key, expected in fields:
        observed = record.get(key)
        if (
            expected is not None
            and observed is not None
            and (type(observed) not in (int, float) or observed != expected)
        ):
            return False  # Preserve the existing exact native-to-native check.
        if expected is not None and 0 < expected <= 1e12:
            native_quote[unit] = expected / 1000
    # Use the original normalized measure, not the rounded unit price or a size from the query.
    qty = offer.package_quantity
    for unit in UNIT_PRIORITY:
        if unit == offer.unit_price_unit and qty is not None and 0 < qty <= 1e12:
            quoted.setdefault(unit, qty)
    if not (quoted or native_quote):
        return True  # There is no original pack size to recheck.

    card = _card_pack(record)
    if card is None or uncertain_pack_size(offer.title) or quantities_conflict(quoted, native_quote):
        return None
    title, shown, native_card = card
    expected_pack, card_pack = native_quote | quoted, native_card | shown
    if quantities_conflict(expected_pack, card_pack):
        return False
    if expected_pack.keys() - card_pack.keys():
        return None
    expected_counts, observed_counts = _multipack_counts(offer.title), _multipack_counts(title)
    for unit in expected_pack.keys() & (expected_counts.keys() | observed_counts.keys()):
        expected_parts, observed_parts = expected_counts.get(unit), observed_counts.get(unit)
        if not expected_parts or not observed_parts or len(expected_parts) != 1 or len(observed_parts) != 1:
            return None  # A matching total alone cannot prove the composition of a multipack.
        if expected_parts != observed_parts:
            return False
    return True


def _same_online_tiers(offer: MarketOffer, record: Mapping[str, Any]) -> bool:
    """Keep only a matching full online schedule, never a summary, partial tier or other channel."""
    levels = record.get("wholesale_tiers")
    if (
        offer.source != "metro"
        or not offer.store_key
        or record.get("price_unit") != "per_item"
        or record.get("is_promo") is not False
        or not isinstance(levels, list)
        or len(levels) > 128
    ):
        return False
    online = set()
    for item in levels:
        tier = _mapping(item)
        if tier.get("channel") != "online":
            continue
        qty, price = tier.get("min_qty"), tier.get("price_rub")
        if (
            tier.get("price_unit") != "per_item"
            or not isinstance(qty, (int, float))
            or not 2 <= qty <= 1e6
            or not float(qty).is_integer()
            or not isinstance(price, (int, float))
            or isinstance(price, bool)
            or not 0 < price <= 1e12
        ):
            return False
        online.add((qty, price))
    return online == set(offer.sale_terms.online_tiers)


def _checked_offer(
    offer: MarketOffer,
    evidence: OfferFreshness,
    record: Mapping[str, Any],
    receipt: _CardTerms,
) -> MarketOffer:
    """Intersect card proof with the original quote. Never add a tier or increase a known limit."""
    terms = offer.sale_terms
    if not evidence.price_verified or not evidence.stock_verified:
        record = {}
    available = _stock_limit(offer.source, record)
    if available is not None and terms.stock_bound is not None:
        available = min(terms.stock_bound, available)
    # A yes/no card cannot raise the old ceiling or turn it into a new quantity observation.
    listing_limit = terms.stock_bound if available is None else None
    tiers = terms.online_tiers if terms.online_tiers and _same_online_tiers(offer, record) else ()
    promotions, lost = rechecked_promotions(offer, record, receipt.scope(offer.source, record))
    return offer.model_copy(
        update={
            "freshness": evidence,
            "promotions": promotions,
            "sale_terms": replace(terms, available=available, listing_limit=listing_limit, online_tiers=tiers),
            "unconfirmed_sale_terms": lost or tiers != terms.online_tiers,
        }
    )


def _target(offer: MarketOffer) -> str:
    if offer.url and CARD_ARG_NAMES.get(offer.source, "").endswith("slug_or_url"):
        return offer.url
    return offer.product_id or offer.url


def _unconfirmed(offer: MarketOffer, *, mismatch: bool = False) -> OfferFreshness:
    previous = offer.freshness or OfferFreshness()
    return previous.model_copy(
        update={
            "verification_status": "verification_mismatch" if mismatch else "verification_failed",
            "price_verified": False,
            "identity_verified": False,
            "stock_verified": False,
            "card_in_stock": None,
        }
    )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


# The adapter may dispatch a slug, handle or article instead of the ordinary catalog id.
# An unrelated secondary identifier must not override a conflicting primary id.
_ALTERNATE_IDS: dict[str, tuple[str, ...]] = {
    "wildberries": ("nm_id",),
    "lamoda": ("sku",),
    "zdravcity": ("alias",),
    "kns": ("slug", "product_id"),
    "lavka": ("slug", "product_id"),
    "vkusvill": ("slug", "product_id"),
    "metro": ("slug", "article", "product_id"),
    "auchan": ("code", "product_id", "offer_id"),
    "chitaigorod": ("product_id", "slug"),
    "bit28": ("product_id", "slug"),
    "playerok": ("item_id", "slug"),
}


def _identifier(value: object) -> str:
    return str(value) if isinstance(value, str) or type(value) is int else ""


def _same_listing(offer: MarketOffer, record: Mapping[str, Any]) -> bool | None:
    """Reject contrary evidence; missing evidence is not itself a mismatch."""
    if offer.source == "lenta" and (target := current_location().region):
        # The browser can switch catalogs after search, independently of a quoted branch.
        region = region_slug(record.get("region"))
        if region.lower() != target:
            return False if region else None
    if offer.source == "auchan":
        # The merchant selected the catalog. Only stock.storeId can substantiate the listing.
        # Failure to join stock nodes does not by itself prove a different product identity.
        node = record.get("quoted_store_id")
        if type(node) is not int or not 0 < node < 10**12 or str(node) != offer.store_key:
            return None
    elif offer.store_key:
        store_field = {"magnit": "store_code", "yandex_eda": "place_slug"}.get(offer.source, "store_id")
        place = _identifier(record.get(f"quoted_{store_field}", record.get(store_field)))
        if place != offer.store_key:
            return False if place else None
    if offer.variant_id:
        field = {"yandex_market": "sku_id", "petrovich": "mpn"}.get(offer.source, "sku")
        variant = _identifier(record.get(field))
        if variant != offer.variant_id:
            return False if variant else None
    if offer.source == "ozon":
        # OzonCardResponse does not expose an id. The verifier has bound its price to
        # the requested SKU; this does NOT establish a manufacturer/variant match.
        sku = _identifier(record.get("sku") or record.get("product_id"))
        return not sku or sku == offer.product_id
    if not offer.product_id:
        return None
    if offer.source == "yandex_eda" and "/" in offer.product_id:
        place = quoted_eda_place(record)
        product = _identifier(record.get("product_id"))
        return f"{place}/{product}" == offer.product_id if place and product else None
    fields = _ALTERNATE_IDS.get(offer.source)
    if fields is None:
        fields = tuple(key for key in ("product_id", "item_id", "goods_id", "good_id", "offer_id") if key in record)[:1]
    reported = {_identifier(record.get(key)) for key in fields} - {""}
    return offer.product_id in reported if reported else None


def _card_quote_rub(offer: MarketOffer) -> float | None:
    # Both cards quote the item before duty. Keep the original estimate for ranking only.
    if offer.source in ("aliexpress", "ozon") and offer.landed_price_rub is not None:
        return offer.price_native
    return offer.price_rub


def _same_eda_rate(offer: MarketOffer, record: Mapping[str, Any]) -> bool | None:
    """A weighed step and its everyday kg rate are independent parts of the quote."""
    if offer.source != "yandex_eda" or offer.sale_terms.basis == "pack" or offer.unit_price_rub is None:
        return True
    rate = coerce_price(record.get("unit_price_rub"))
    if rate is None or record.get("unit_price_unit") != "₽/кг":
        return None
    return offer.unit_price_unit == "kg" and offer.unit_price_rub == rate


def _card_evidence(
    offer: MarketOffer,
    response: Mapping[str, Any],
    record: Mapping[str, Any],
    receipt: CacheObservation | None,
    received_at: datetime,
    policy: FreshnessPolicy,
) -> OfferFreshness:
    """Require the requested record, not the first card, a conditional price or a rounded delta."""
    from compare_connector.url_compare import _extract_in_stock

    payload = _mapping(response.get("card"))
    meta = _mapping(payload.get("meta") or payload.get("_meta"))
    if not payload or payload.get("error") or payload.get("status") == "error" or meta.get("healthy", True) is not True:
        return _unconfirmed(offer)
    if meta.get("cached", False) is not False or (
        receipt is not None and (receipt.cache_hit or receipt.fetched_at is None)
    ):
        return _unconfirmed(offer)  # A cache-only answer cannot prove a fresh re-read.
    if response.get("source") != offer.source or response.get("product_id_or_url") != _target(offer):
        return _unconfirmed(offer, mismatch=True)
    identity = _mapping(_mapping(response.get("identity_verification")).get("match")).get("status")
    same = _same_listing(offer, record)
    if identity == "mismatch" or same is not True:
        return _unconfirmed(offer, mismatch=identity == "mismatch" or same is False)
    same_pack = _same_pack(offer, record)
    if same_pack is not True:
        return _unconfirmed(offer, mismatch=same_pack is False)

    stock = _extract_in_stock(record, source=offer.source)
    if _stock_limit(offer.source, record) == 0:
        stock = False
    if offer.source == "wildberries":
        # The native boolean defaults to false even without a quantity.
        qty = record.get("total_quantity")
        if type(qty) is not int or qty < 0 or stock is not (qty > 0):
            stock = None
    fetched_at = receipt.fetched_at if receipt is not None else received_at
    old_expiry = offer.freshness.offer_expires_at if offer.freshness else None
    try:
        card = OfferFreshness(
            data_origin="product_card",
            fetched_at=fetched_at,
            source_observed_at=record.get("source_observed_at"),
            price_observed_at=record.get("price_observed_at"),
            stock_observed_at=record.get("stock_observed_at"),
            offer_expires_at=record.get("offer_expires_at") or old_expiry,
            cache_hit=False,
            cache_expires_at=receipt.cache_expires_at if receipt else None,
            stock_verified=stock is True,
            card_in_stock=stock,
            identity_verified=identity == "exact",
        )
    except ValueError:
        return _unconfirmed(offer)  # Malformed shop clocks do not fall back to "now".

    price = _mapping(response.get("price_verification"))
    observed = coerce_price(price.get("observed_price_rub"))
    expected = coerce_price(price.get("expected_price_rub"))
    quote = _card_quote_rub(offer)
    regular = price.get("price_kind") in (None, "", "regular") and observed is not None
    same_rate = _same_eda_rate(offer, record)
    changed = regular and (price.get("matches") is False or observed != quote or same_rate is False)
    if not regular or changed or same_rate is None or price.get("matches") is not True or expected != quote:
        # Keep the old amount and its age. A separate, explicitly observed stock
        # value may still be current for this same listing, even at a new price.
        prior = _unconfirmed(offer, mismatch=changed)
        prior.identity_verified = card.identity_verified
        if stock is not None:
            prior.stock_fetched_at = card.fetched_at
            prior.stock_observed_at = card.stock_observed_at or card.source_observed_at
            prior.stock_cache_age_s = None
            prior.card_in_stock = stock
            prior.stock_verified = card.stock_verified
        return prior

    if stock is None and offer.in_stock is not None and offer.freshness is not None:
        # The original stock signal remains in MarketOffer; preserve only its old clocks.
        card.stock_fetched_at, card.stock_observed_at, card.stock_cache_age_s = _stock_clocks(offer.freshness)
    age = _age_status(card, policy, received_at)
    if age != "fresh" or (card.offer_expires_at is not None and card.offer_expires_at <= received_at):
        card.verification_status = "verification_failed"
        card.verified_at = offer.freshness.verified_at if offer.freshness else None
    else:
        card.verification_status = "card_verified"
        card.verified_at = card.fetched_at
        card.price_verified = True
        if offer.source == "magnit" and isinstance(pickup_only := record.get("pickup_only"), bool):
            card._card_pickup_only = pickup_only
    return card


def _candidate_indexes(
    offers: list[MarketOffer],
    assessed: list[MarketOffer],
    candidates: Sequence[MarketOffer] | None,
    limit: int,
) -> list[int]:
    positions = {id(row): index for index, row in enumerate(offers)}
    selected: list[int] = []
    seen = set()
    for row in offers if candidates is None else candidates:
        index = positions.get(id(row))
        if index is None or not _ranks_in_rubles(row) or row.in_stock is False:
            continue
        facts = assessed[index].freshness
        if facts is not None and facts.status == "expired":
            continue
        target = _target(row)
        key = (row.source, row.store_key, row.product_id or target, row.variant_id)
        if not row.source or not target.strip() or len(target) > 400 or key in seen:
            continue
        seen.add(key)
        selected.append(index)
        if len(selected) == limit:
            break
    return selected


async def _read_card(offer: MarketOffer, verify: VerifyOffer) -> _CardReply:
    """Classify failures inside the dispatch: a queued call must see an interruption before it starts."""
    try:
        response = await verify(
            source=offer.source,
            product_id_or_url=_target(offer),
            expected_price_rub=_card_quote_rub(offer),
            expected_identity=offer.identity,
            expected_variant_id=offer.variant_id if offer.source == "yandex_market" and offer.variant_id else None,
        )
    except Exception as exc:
        return SourceOutcome(source=offer.source, **_source_error(exc)), None
    return SourceOutcome(source=offer.source, status="ok"), response


# START_CONTRACT: apply_freshness_policy
# PURPOSE: Apply age limits and optional card checks to a ranked list without mutating offers or dropping failures.
# INPUTS: Existing rows and ranked subset, policy, verifier, optional source gate, shared time budget and pause sink.
# OUTPUTS: Copies in the original order; with no policy the original list is returned untouched.
# SIDE_EFFECTS: At most verify_top_n sequential checks with scoped refresh; report typed pauses. Cancellation propagates.
# END_CONTRACT: apply_freshness_policy
async def apply_freshness_policy(
    offers: list[MarketOffer],
    policy: FreshnessPolicy | None,
    *,
    candidates: Sequence[MarketOffer] | None = None,
    verify_offer: VerifyOffer | None = None,
    timeout_s: float = 45.0,
    now: datetime | None = None,
    card_gate: CardGate | None = None,
    interruptions: dict[str, SourceOutcome] | None = None,
) -> list[MarketOffer]:
    """Use the caller’s candidate order; never promote a failed check or substitute a different price."""
    if policy is None:
        return offers
    moment = now or datetime.now(UTC)
    rows = [_assessed(row, policy, moment) for row in offers]
    if not policy.verify_before_recommendation:
        return rows
    if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("Verification needs a finite positive time budget")
    # A previous check remains historical evidence, not a check made for this recommendation.
    for row in rows:
        previous = row.freshness
        if previous is not None and previous.verification_status == "card_verified":
            previous.verification_status = "unknown"
            previous.price_verified = previous.stock_verified = previous.identity_verified = False
    loop = asyncio.get_running_loop()
    from compare_connector.url_compare import unwrap_card_record

    deadline = loop.time() + timeout_s
    unavailable: set[str] = set()
    for index in _candidate_indexes(offers, rows, candidates, policy.verify_top_n):
        offer = rows[index]
        if offer.source in unavailable:
            continue
        card_terms = _CardTerms()
        record: dict[str, Any] = {}
        if verify_offer is None or loop.time() >= deadline:
            evidence = _unconfirmed(offer)
        else:
            token = _CURRENT_CARD.set(card_terms)
            try:
                with observe_offers(refresh=True) as reads:
                    async with asyncio.timeout_at(deadline):
                        read_card = partial(_read_card, offer, verify_offer)
                        if card_gate is None:
                            outcome, response = await read_card()
                        else:
                            outcome, response = await card_gate(offer.source, read_card, skipped=None)
            except TimeoutError:
                outcome, response = SourceOutcome(source=offer.source, status="timeout"), None
            finally:
                _CURRENT_CARD.reset(token)
            if outcome.status != "ok":
                # A wrong SKU is local to this listing, not a reason to pause the shop.
                mismatch = (
                    offer.source == "yandex_market"
                    and bool(offer.variant_id)
                    and outcome.error_code == "bad_request"
                    and outcome.detail.startswith("yandex variant mismatch:")
                )
                evidence = _unconfirmed(offer, mismatch=mismatch)
                if not mismatch:
                    unavailable.add(offer.source)
                    _report_card_pause(outcome, interruptions)
            else:
                payload = _mapping(_mapping(response).get("card"))
                record = unwrap_card_record(payload, source=offer.source, product_id=offer.product_id)
                record = card_terms.project(offer.source, record)
                evidence = _card_evidence(
                    offer, _mapping(response), record, reads.observation, now or datetime.now(UTC), policy
                )
        rows[index] = _checked_offer(offer, evidence, record, card_terms)
    # Earlier candidates can age while later cards are read.
    finished = now or datetime.now(UTC)
    return [_assessed(row, policy, finished) for row in rows]


# END_BLOCK_CARD_VERIFICATION
