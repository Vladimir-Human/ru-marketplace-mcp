"""Attach source evidence before fan-in and qualify winners before the answer-size cut."""

# START_MODULE_CONTRACT
# PURPOSE: Keep native checkout evidence and observation clocks through comparison and qualify only the requested shortlist.
# KEYWORDS: manual handoff, partial search, interrupted verification, retry delay.
# SCOPE: One existing isolated source dispatch or one full ranked response. No transport, address handling or logging.
# DEPENDS: compare_connector.adapt,deal_adapters,decide,freshness,grocery_location,models_output,unit_price; stdlib collections.abc,copy.
# LINKS: M-OFFER-FLOW; M-COMPARE; M-COMPARE-FRESHNESS; M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.evidence;
#        R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification; R-COMPARE-PRICE-CONTEXT;
#        M-COMPARE-DEAL-ADAPTERS; R-COMPARE-GROCERY-DEALS.roles; R-CHALLENGE-ACTION; R-COMPARE-BASKET.interruption;
#        R-GROCERY-WATCH.coverage; R-COMPARE-BASKET.freshness; R-COMPARE-GROCERY-DEALS.coverage.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# observed_source: Capture one task-local load/lookup and location before gather flattens the batch.
# _legacy_evidence: Supply unknown facts for unobserved rows without changing any historical decision.
# eligible_offer: Additional policy gate for comparison and URL alternatives.
# interrupted_sources: Overlay card recovery fields on listing receipts for comparisons and deals.
# _with_interruptions: Mark interrupted comparisons partial once, retaining unrelated failures.
# qualify: Allow a quantity-specific card order without changing the shelf ranking or dropping evidence.
# at_publication: Reapply the same selection to aged receipts after a potentially blocking history write.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from copy import copy

from compare_connector.adapt import OfferBatch
from compare_connector.deal_adapters import transfer_native
from compare_connector.decide import (
    _rank_priced_offers,
    _relevance_warnings,
    _select_comparable,
    _split_comparable_outliers,
)
from compare_connector.freshness import (
    CardGate,
    FreshnessPolicy,
    VerifyOffer,
    annotate_offers,
    apply_freshness_policy,
    assess_freshness,
    observe_offers,
    reassess_offers,
    recommendable,
)
from compare_connector.grocery_location import location_evidence
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.unit_price import SortBy, extract_quantities

__all__ = ["CardShortlist", "at_publication", "eligible_offer", "interrupted_sources", "observed_source", "qualify"]

CardShortlist = Callable[[list[MarketOffer]], list[MarketOffer]]
_SourceReply = tuple[SourceOutcome, list[MarketOffer]]
_OBSERVATION_ONLY = FreshnessPolicy()


# START_BLOCK_SOURCE_EVIDENCE
def _located(name: str, outcome: SourceOutcome, offers: list[MarketOffer]) -> SourceOutcome:
    if getattr(outcome, "location", None) is not None:
        return outcome
    location = location_evidence(name, offers, outcome)
    return outcome.model_copy(update={"location": location}) if location is not None else outcome


# START_CONTRACT: observed_source
# PURPOSE: Keep the observed checkout distinct from the selector, and receipt age distinct from outcome.observed_at.
# INPUTS: Canonical source and the existing bounded source call, under the caller’s bound grocery location.
# OUTPUTS: Typed outcome and annotated offers, retaining the batch subtype and diagnostics for direct callers.
# SIDE_EFFECTS: Runs the supplied call once in a task-local observation scope. No new requests or cache writes.
# END_CONTRACT: observed_source
async def observed_source(name: str, call: Callable[[], Awaitable[_SourceReply]]) -> _SourceReply:
    with observe_offers() as reads:
        outcome, offers = await call()
    outcome = _located(name, outcome, offers)
    annotated = annotate_offers(offers, reads, _OBSERVATION_ONLY)
    transfer_native(outcome, offers, annotated)
    if isinstance(offers, OfferBatch):
        batch = copy(offers)
        batch[:] = annotated
        return outcome, batch
    return outcome, annotated


def _legacy_evidence(response: CompareResponse) -> CompareResponse:
    """Raw or replayed rows without a receipt get unknown age. Do not reselect either winner."""

    def annotate(row: MarketOffer) -> MarketOffer:
        if row.freshness is not None:
            return row
        return row.model_copy(update={"freshness": assess_freshness(row, _OBSERVATION_ONLY)})

    return response.model_copy(
        update={
            "offers": [annotate(row) for row in response.offers],
            "cheapest": annotate(response.cheapest) if response.cheapest is not None else None,
            "cheapest_comparable": annotate(response.cheapest_comparable)
            if response.cheapest_comparable is not None
            else None,
        }
    )


# END_BLOCK_SOURCE_EVIDENCE


# START_BLOCK_WINNER_POLICY
def eligible_offer(offer: MarketOffer, policy: FreshnessPolicy, *, in_stock_only: bool) -> bool:
    """An explicitly over-age quote is evidence, not a recommendation. Require freshness to reject unknown ages too."""
    if offer.freshness is not None and offer.freshness.status == "stale":
        return False
    return recommendable(offer, policy, require_stock=in_stock_only)


def _winner_warnings(
    response: CompareResponse,
    eligible: list[MarketOffer],
    outliers: list[MarketOffer],
    comparable: MarketOffer | None,
    excluded: int,
) -> list[str]:
    # These notes describe the old winners, not the source outcomes. Keep all source,
    # coverage and mismatch diagnostics and replace only the now obsolete decision notes.
    decision_notes = ("relevance:", "condition:", "price_outlier:", "comparable_price:", "freshness:")
    warnings = [w for w in response.warnings if not w.startswith(decision_notes)]
    warnings.extend(_relevance_warnings(response.query, eligible, outliers, comparable))
    if eligible and eligible[0] is not comparable:
        warnings.append("comparable_price: the lowest eligible price is not a like-for-like recommendation")
    warnings.append(
        f"freshness: {excluded} ranked offer(s) did not meet the requested age, availability or card checks; "
        "kept as evidence only"
    )
    return warnings


def interrupted_sources(
    receipts: Iterable[SourceOutcome], interruptions: dict[str, SourceOutcome]
) -> list[SourceOutcome]:
    """A card pause supersedes a successful search, not its listing evidence or a prior failure."""
    outcomes = []
    for receipt in receipts:
        if receipt.status == "ok" and (failure := interruptions.get(receipt.source)) is not None:
            # Keep only the recovery signals from the card. Neither exception text nor another line’s
            # listing counts, observation time or location are evidence about this search.
            receipt = failure.model_copy(
                update={
                    "warnings": receipt.warnings,
                    "offers_returned": receipt.offers_returned,
                    "observed_at": receipt.observed_at,
                    "elapsed_ms": receipt.elapsed_ms,
                    "region": receipt.region,
                    "location": receipt.location,
                }
            )
        outcomes.append(receipt)
    return outcomes


def _with_interruptions(response: CompareResponse, interruptions: dict[str, SourceOutcome]) -> CompareResponse:
    if not interruptions:
        return response
    outcomes = interrupted_sources(response.source_outcomes, interruptions)
    failed = [item.source for item in outcomes if item.status != "ok"]
    # The listing-only coverage note may still list a paused shop as successful.
    warnings = [note for note in response.warnings if not note.startswith("partial:")]
    warnings.append(f"partial: search or requested card verification incomplete for {', '.join(failed)}")
    return response.model_copy(
        update={
            "source_outcomes": outcomes,
            "sources_ok": [name for name in response.sources_ok if name not in interruptions],
            "complete": False,
            "warnings": warnings,
        }
    )


# START_CONTRACT: qualify
# PURPOSE: Re-evaluate both winners on the complete, pre-fit response and add unresolved location evidence for skips.
# INPUTS: Full response, policy, verifier, stock and sort controls, time budget, card gate and whole-line selector.
# OUTPUTS: Original evidence and structured interruptions, eligible winners, spread and one bounded exclusion note.
# SIDE_EFFECTS: Only explicitly requested bounded card checks. None with no policy.
# END_CONTRACT: qualify
async def qualify(
    response: CompareResponse,
    *,
    policy: FreshnessPolicy | None,
    verify_offer: VerifyOffer | None,
    in_stock_only: bool = False,
    timeout_s: float = 45.0,
    sort_by: SortBy = "price",
    card_gate: CardGate | None = None,
    card_shortlist: CardShortlist | None = None,
) -> CompareResponse:
    # Preflight failures and overall timeouts can bypass observed_source entirely.
    outcomes = [_located(item.source, item, []) for item in response.source_outcomes]
    response = response.model_copy(update={"source_outcomes": outcomes})
    if policy is None:
        return _legacy_evidence(response)

    pool, outliers, candidates = _shortlist(response, in_stock_only, sort_by)
    # A small pack can be a sticker outlier but a normal whole-line purchase. Give the
    # basket all original rows; even an empty line shortlist must not fall back to shelf prices.
    checks = candidates
    if policy.verify_before_recommendation and card_shortlist is not None:
        checks = card_shortlist(response.offers)
    interruptions: dict[str, SourceOutcome] = {}
    rows = await apply_freshness_policy(
        response.offers,
        policy,
        candidates=checks,
        verify_offer=verify_offer,
        timeout_s=timeout_s,
        card_gate=card_gate,
        interruptions=interruptions,
    )
    response = _with_interruptions(response, interruptions)
    return _project(response, rows, policy, in_stock_only, pool, outliers, candidates)


def at_publication(
    response: CompareResponse, policy: FreshnessPolicy, in_stock_only: bool, sort_by: SortBy
) -> CompareResponse:
    """Age existing receipts only. Never issue another card request or reset its outcome."""
    rows = reassess_offers(response.offers, policy)
    if all(old.freshness == new.freshness for old, new in zip(response.offers, rows, strict=True)):
        return response
    return _project(response, rows, policy, in_stock_only, *_shortlist(response, in_stock_only, sort_by))


def _shortlist(
    response: CompareResponse, in_stock_only: bool, sort_by: SortBy
) -> tuple[list[MarketOffer], list[MarketOffer], list[MarketOffer]]:
    # Establish the unit family and the outlier floor on the original evidence. Removing
    # stale rows cannot make a different unit or an already suspected replica comparable.
    _, _, pool, _, basis, _ = _rank_priced_offers(
        response.offers,
        in_stock_only=in_stock_only,
        sort_by=sort_by,
        preferred_unit=next(iter(extract_quantities(response.query)), None),
    )
    comparable, _ = _select_comparable(response.query, pool)
    outliers, candidates = _split_comparable_outliers(comparable, sort_by=basis)
    return pool, outliers, candidates


def _project(
    response: CompareResponse,
    rows: list[MarketOffer],
    policy: FreshnessPolicy,
    in_stock_only: bool,
    pool: list[MarketOffer],
    outliers: list[MarketOffer],
    candidates: list[MarketOffer],
) -> CompareResponse:
    # Project by original row, never by SKU alone: distinct variants and storefronts
    # must not borrow each other’s successful card check.
    approved = {
        id(original): assessed
        for original, assessed in zip(response.offers, rows, strict=True)
        if eligible_offer(assessed, policy, in_stock_only=in_stock_only)
    }
    eligible = [approved[id(row)] for row in pool if id(row) in approved]
    winner = next((approved[id(row)] for row in candidates if id(row) in approved), None)
    prices = [row.price_rub for row in eligible if row.price_rub is not None]
    excluded = len(pool) - len(eligible)
    warnings = response.warnings
    if excluded:
        skipped = [approved[id(row)] for row in outliers if id(row) in approved]
        warnings = _winner_warnings(response, eligible, skipped, winner, excluded)
    return response.model_copy(
        update={
            "offers": rows,
            "cheapest": eligible[0] if eligible else None,
            "cheapest_comparable": winner,
            "price_spread_rub": round(max(prices) - min(prices), 2) if len(prices) >= 2 else None,
            "warnings": warnings,
        }
    )


# END_BLOCK_WINNER_POLICY
