"""Apply the shared age and card policy without confusing a price match with a promotion match.

START_MODULE_CONTRACT
PURPOSE: Keep the search receipt and advertised terms bound to their original offer and only confirm
         a discount when the same product card corroborates the price, stock, pack and required terms.
SCOPE: One pre-ranked grocery sample. Reuse the authorized verifier, its refresh scope and its total
       budget. No transport, extra lookups, logging or persistence.
DEPENDS: compare_connector.deal_models, freshness, models_output, unit_price, url_compare.
LINKS: M-COMPARE-DEAL-FRESHNESS; M-COMPARE-DEALS; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification;
       M-COMPARE-FRESHNESS; R-COMPARE-GROCERY-DEALS.roles; R-COMPARE-GROCERY-DEALS.eligibility; R-NO-FABRICATION.
       R-COMPARE-GROCERY-DEALS.coverage; R-CHALLENGE-ACTION.
KEYWORDS: interrupted shortlist, store cooldown, retained tab, promotion proof.
END_MODULE_CONTRACT
START_MODULE_MAP
  Quote: Keep each promotion with the exact source object until final serialization.
  _matching_pack: Require all native and displayed card measures to repeat the advertised pack.
  verify_quotes: Bound card calls once for the filtered sample and forward source pauses separately from quote checks.
  qualify_quote: Retain exclusions as evidence and never verify a discount through a shelf price alone.
END_MODULE_MAP
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from compare_connector.deal_models import DealCandidate, DealRequest, DealTerms, Promotion
from compare_connector.freshness import (
    FreshnessPolicy,
    VerifyOffer,
    _card_pack,
    apply_freshness_policy,
    assess_freshness,
)
from compare_connector.models_output import MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.unit_price import (
    _MULTIPACK_COUNT_FIRST,
    _MULTIPACK_PO,
    _MULTIPACK_UNIT_FIRST,
    _clean_text,
)
from compare_connector.url_compare import unwrap_card_record


@dataclass(frozen=True, slots=True)
class Quote:
    candidate: DealCandidate
    row: Promotion
    peer: DealCandidate | None = None

    @property
    def key(self) -> tuple[object, ...]:
        # History adds derived fields to the row after verification. Keep the original offer
        # reference and every displayed prerequisite, not a join by product or price.
        return (id(self.candidate.offer), self.row.price_role, *(getattr(self.row, k) for k in DealTerms.model_fields))


@dataclass(frozen=True, slots=True)
class CardCheck:
    offer: MarketOffer
    matched: bool

    def at_time(self, policy: FreshnessPolicy, now: datetime) -> CardCheck:
        """Elapsed time can revoke a match, never establish a missing term or a new card read."""
        info = assess_freshness(self.offer, policy, now=now)
        valid = self.matched and info.status == "fresh" and info.price_verified and info.stock_verified
        return CardCheck(self.offer.model_copy(update={"freshness": info}), valid)


# START_BLOCK_TERMS
def _pack_counts(title: str) -> list[str]:
    # The shared extractor normalizes 2 × 125 g and 250 g to the same *total*, not the same pack.
    text = _clean_text(title)
    return [
        match["count"]
        for rule in (_MULTIPACK_COUNT_FIRST, _MULTIPACK_PO, _MULTIPACK_UNIT_FIRST)
        for match in rule.finditer(text)
    ]


def _matching_pack(row: Promotion, card: Mapping[str, Any]) -> bool:
    if row.sale_basis != "pack" or not row.package_quantity or not row.unit_price_unit:
        return False
    pack = _card_pack(card)
    if pack is None:
        return False
    title, measures, native = pack
    if _pack_counts(row.title) != _pack_counts(title):
        return False
    for unit, value in native.items():
        if unit != row.unit_price_unit or not math.isclose(value, row.package_quantity):
            return False
    return measures == {row.unit_price_unit: row.package_quantity} if measures else bool(native)


def _repeated(row: Promotion, card: Mapping[str, Any]) -> bool:
    """A serialized amount cannot establish a private card-only role; _condition checks that separately."""
    if not row.store_key or card.get("price_rub") != row.regular_price_rub or not _matching_pack(row, card):
        return False
    if row.old_price_rub and (
        isinstance(card.get("old_price_rub"), bool) or card.get("old_price_rub") != row.old_price_rub
    ):
        return False
    if row.discount_basis == "native" and (
        isinstance(card.get("discount_percent"), bool) or card.get("discount_percent") != row.advertised_discount_pct
    ):
        return False
    if any(getattr(row, field) and getattr(row, field) != card.get(field) for field in ("starts_at", "ends_at")):
        return False
    if row.price_role == "conditional":
        return bool(row.conditional_price_rub)
    if row.price_role != "ordinary":
        return False
    if row.promotion_price_rub is None:
        return True  # A historical or cross-store advantage can concern an unadvertised shelf price.
    if row.promotion_type == "clearance" and (not row.campaign_name or card.get("promo_notice") != row.campaign_name):
        return False
    return card.get("is_promo") is not False and bool(
        row.old_price_rub or row.advertised_discount_pct or card.get("is_promo") is True
    )


def _condition(quote: Quote, checked: MarketOffer) -> bool:
    row = quote.row
    if row.price_role != "conditional":
        return True
    origin = (row.source, row.store_key, row.product_id, row.variant_id or "")
    kinds = {"loyalty_price": "loyalty", "first_order": "first_order", "multi_buy": "wholesale"}
    return any(
        term.confirmed
        and term in quote.candidate.bound_promotions
        and term.origin == origin
        and term.kind == kinds.get(row.promotion_type)
        and term.unit_price_rub == row.conditional_price_rub
        and term.loyalty_program == row.loyalty_program
        and term.min_qty == row.min_quantity
        for term in checked.promotions
    )


# END_BLOCK_TERMS


# START_BLOCK_VERIFICATION
# START_CONTRACT: verify_quotes
# PURPOSE: Reuse the shared shortlist policy once on actual matched listings and require separate promotion proof.
# INPUTS: Filtered quotes, request, paused stores, verifier, shared budget, test clock and source interruption sink.
# OUTPUTS: Checks by the exact quote object. No keys, articles or URLs are assumed globally unique.
# SIDE_EFFECTS: At most verify_top_n authorized checks. Report typed source pauses; cancellation propagates.
# END_CONTRACT: verify_quotes
async def verify_quotes(
    ranked: Sequence[Quote],
    request: DealRequest,
    *,
    paused: set[str],
    verify_offer: VerifyOffer | None,
    timeout_s: float,
    now: datetime | None,
    interruptions: dict[str, SourceOutcome] | None = None,
) -> dict[tuple[object, ...], CardCheck]:
    policy = request.freshness
    if not policy or not policy.verify_before_recommendation or timeout_s <= 0 or verify_offer is None:
        return {}
    offers: dict[int, MarketOffer] = {}
    bindings: dict[int, list[Quote]] = {}
    start = int(request.cursor or 0)
    for quote in ranked[start : start + request.limit]:
        c, row = quote.candidate, quote.row
        if row.source in paused or row.eligibility == "not_eligible" or row.price_role == "unknown":
            continue
        if not row.regular_price_rub or not row.store_key or row.sale_basis != "pack" or not row.package_quantity:
            continue
        if row.price_role == "conditional" and row.promotion_type == "unknown":
            continue
        key = id(c.offer)
        if key not in offers:
            # The shared verifier receives this identity by reference. Give each listing its own token,
            # even when variants, native handles and every price are identical in two branches.
            identity = c.offer.identity.model_copy(update={"gtin": row.gtin or c.offer.identity.gtin})
            offers[key] = c.offer.model_copy(update={"identity": identity, "promotions": c.bound_promotions})
        bindings.setdefault(id(offers[key].identity), []).append(quote)

    repeated: set[int] = set()

    async def verify(**kwargs: Any) -> dict[str, Any]:
        response = await verify_offer(**kwargs)
        payload = response.get("card")
        if isinstance(payload, dict):
            for quote in bindings.get(id(kwargs.get("expected_identity")), []):
                row = quote.row
                card = unwrap_card_record(payload, source=row.source, product_id=row.product_id)
                if _repeated(row, card):
                    repeated.add(id(row))
        return response

    checked = await apply_freshness_policy(
        list(offers.values()), policy, verify_offer=verify, timeout_s=timeout_s, now=now, interruptions=interruptions
    )
    results = {}
    for original, actual in zip(offers.values(), checked, strict=True):
        age = actual.freshness
        if age is None or age.verification_status not in {
            "card_verified",
            "verification_failed",
            "verification_mismatch",
        }:
            continue
        for quote in bindings[id(original.identity)]:
            proven = (
                age.verification_status == "card_verified"
                and age.status == "fresh"
                and age.price_verified
                and age.stock_verified
                and id(quote.row) in repeated
                and _condition(quote, actual)
            )
            results[quote.key] = CardCheck(actual, proven)
    return results


def qualify_quote(quote: Quote, policy: FreshnessPolicy | None, check: CardCheck | None) -> Promotion:
    """Never replace the search price. Unchecked or failed discounts remain annotated evidence only."""
    row = quote.row
    if policy is None:
        return row
    if not policy.verify_before_recommendation:
        if not policy.require_fresh or row.fresh is True:
            return row
        return row.model_copy(update={"reasons": [*row.reasons, "freshness_required"]})
    receipt = row.freshness or OfferFreshness()
    info = check.offer.freshness if check else receipt
    updates: dict[str, Any] = {"freshness": info, "search_freshness": receipt if check else None}
    reasons = list(row.reasons)
    # A checked listing cannot prove what an unchecked peer costs.
    if quote.peer is not None:
        updates.update(
            cross_store_price_advantage_rub=None,
            comparison_source=None,
            comparison_store_key=None,
            savings_unknown=row.historically_verified_savings_rub is None,
        )
        reasons = [r for r in reasons if r != "cross_store_price_advantage"]
        reasons.append("comparison_unverified")
    if check and check.matched:
        updates.update(fresh=True, promotion_verified=row.promotion_type != "unknown")
        reasons = [r for r in reasons if r not in {"freshness_unknown", "stale_observation"}]
    else:
        rejected = row.eligibility == "not_eligible" or (info is not None and info.card_in_stock is False)
        updates.update(
            eligibility="not_eligible" if rejected else "unknown",
            history_status="unknown",
            history_count=None,
            history_median_rub=None,
            historically_verified_discount_pct=None,
            historically_verified_savings_rub=None,
            savings_unknown=True,
        )
        if check:
            updates["fresh"] = None if info and info.price_verified else False
        reasons = [r for r in reasons if not r.startswith("history_")]
        reasons.append("promotion_unverified")
    return row.model_copy(update={**updates, "reasons": reasons})


# END_BLOCK_VERIFICATION
