"""Translate *existing* typed grocery search evidence. No new connector or upstream call.

START_MODULE_CONTRACT
PURPOSE: Preserve independent prices that the ordinary comparison intentionally leaves out.
SCOPE: Narrow projection of an already parsed search row. Never infer terms from a warning,
       title, cashback, offline minimum or the existence of a lower number alone.
DEPENDS: mcp_core.resilience; compare_connector.deal_models, models_output, identity, grocery_pricing, promotion_rules.
LINKS: M-COMPARE-DEAL-ADAPTERS; M-ADAPTERS-GROCERY; M-GROCERY-PRICING; R-COMPARE-GROCERY-DEALS.roles;
       R-COMPARE-GROCERY-DEALS.eligibility; R-GROCERY-PRICING.offer; R-NO-FABRICATION.
KEYWORDS: Х5 Клуб, combined minimum, restricted quotes, unconfirmed terms.
END_MODULE_CONTRACT
START_MODULE_MAP
  native_terms: Project independent quotes without separating joint card and pack requirements.
  offer_candidate: Accept plain MarketOffer facts even without any native observation.
  checkout_promotions: Project typed terms for the exact listing supplied by a profile checkout.
  collect_native / observe_native: Capture only normalized facts during a scoped deal search.
  transfer_native: Rebind each captured record to exactly one annotated copy, retaining its receipt.
  observed_candidate: Look up only the supplied offer object, falling back to its ordinary facts.
END_MODULE_MAP
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Literal

from mcp_core.resilience import coerce_price
from pydantic import BaseModel

from compare_connector.deal_models import GROCERY, DealCandidate, DealTerms
from compare_connector.grocery_pricing import native_promotions, native_scope, x5_card_condition
from compare_connector.identity import normalize_gtin
from compare_connector.models_output import MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.promotion_rules import OfferPromotion


# START_BLOCK_NATIVE_TERMS
def _amount(value: object) -> float | None:
    price = coerce_price(value)
    return price if price is not None and price <= 1e12 else None


def _percent(value: object) -> float | None:
    pct = _amount(value)
    return pct if pct is not None and pct <= 100 else None


def _label(row: object, name: str) -> str | None:
    value = getattr(row, name, None)
    if not isinstance(value, str) or len(value) > 250:
        return None
    return " ".join(value.split()) or None


def _threshold(label: str | None) -> tuple[float | None, Literal["kg", "pcs"] | None]:
    # Only the displayed quantity. A day/month in «по 06.12» is NOT a year-qualified end date.
    match = re.fullmatch(
        r"(?:При покупке )?от ([0-9]{1,6}(?:[.,][0-9]{1,3})?) (шт|кг)\.?(?: по [0-9]{2}\.[0-9]{2})?",
        label or "",
        re.IGNORECASE,
    )
    if match:
        minimum = _amount(match[1].replace(",", "."))
        if minimum and match[2].lower() == "кг":
            return minimum, "kg"
        if minimum and minimum.is_integer() and minimum >= 2:
            return minimum, "pcs"
    return None, None


def _card(
    source: str, price: float, label: str | None, pct: float | None = None, old: float | None = None
) -> DealTerms:
    # In X5 the field named card_price_rub also carries quantity and basket conditions.
    if source in {"pyaterochka", "perekrestok"}:
        minimum, unit = _threshold(label)
        if minimum:
            return DealTerms(
                promotion_type="multi_buy",
                conditional_price_rub=price,
                conditions=label,
                min_quantity=minimum,
                quantity_unit=unit,
            )
        if label == "от суммы корзины":
            return DealTerms(promotion_type="basket_threshold", conditional_price_rub=price, conditions=label)
        club, packs = x5_card_condition(label)
        if club:
            return DealTerms(
                promotion_type="loyalty_price",
                conditional_price_rub=price,
                conditions=label,
                loyalty_program="x5",
                min_quantity=packs,
                quantity_unit="pcs" if packs is not None else None,
            )
    if source in {"globus", "magnit", "auchan", "av", "dixy"}:
        return DealTerms(
            promotion_type="loyalty_price",
            conditional_price_rub=price,
            conditions=label,
            loyalty_program=source,
            advertised_discount_pct=pct,
            old_price_rub=old,
        )
    # The public amount alone collapses Lenta subscriptions and cards. Only the bound
    # adapter event below can carry a private role for the exact listing.
    if source == "lenta":
        label = "loyalty_or_subscription"
    return DealTerms(conditional_price_rub=price, conditions=label, advertised_discount_pct=pct)


def _bulk(source: str, row: object) -> Iterator[DealTerms]:
    if source == "metro":
        # The summary may be in-store only or per kg instead of per pack.
        if getattr(row, "price_unit", None) != "per_item":
            return
        for tier in getattr(row, "wholesale_tiers", ()):
            if tier.channel != "online" or tier.price_unit != "per_item":
                continue
            minimum, price = _amount(tier.min_qty), _amount(tier.price_rub)
            if minimum and minimum >= 2 and minimum.is_integer() and price:
                yield DealTerms(
                    promotion_type="multi_buy",
                    min_quantity=minimum,
                    quantity_unit="pcs",
                    conditional_price_rub=price,
                    advertised_discount_pct=_percent(tier.discount_percent),
                )
    elif source == "auchan":
        minimum = _amount(getattr(row, "progressive_discount_min_qty", None))
        pct = _percent(getattr(row, "progressive_discount_percent", None))
        if minimum and pct and getattr(row, "price_unit", None) == "per_item":
            # The base to which the percentage applies was not stated: do not calculate a price.
            yield DealTerms(
                promotion_type="multi_buy", min_quantity=minimum, quantity_unit="pcs", advertised_discount_pct=pct
            )
    elif source in {"globus", "lenta", "vkusvill"}:
        price = _amount(getattr(row, "wholesale_price_rub", None))
        if not price:
            return
        label = _label(row, "wholesale_condition")
        minimum, unit = _threshold(label)
        count = _amount(getattr(row, "wholesale_min_qty", None))
        if count and count.is_integer() and count >= 2:
            minimum, unit = count, "pcs"
        scope = native_scope(source, row)
        combined = source == "globus" and scope == "card_and_quantity"
        if scope not in (None, "quantity") and not combined:
            yield DealTerms(conditional_price_rub=price, conditions="unverified_quantity_conditions")
            return
        yield DealTerms(
            promotion_type="multi_buy",
            conditional_price_rub=price,
            conditions=label,
            loyalty_program="globus" if combined else None,
            min_quantity=minimum,
            quantity_unit=unit,
        )


# START_CONTRACT: native_terms
# PURPOSE: Preserve separate price roles of the public search item the adapter actually accepted.
# INPUTS: Registry name and a typed native listing, never a raw payload or a diagnostic string.
# OUTPUTS: Zero or more independent offers, with unknown conditions where the native field is ambiguous.
# SIDE_EFFECTS: None.
# END_CONTRACT: native_terms
def native_terms(source: str, item: object) -> tuple[DealTerms, ...]:
    if (
        source not in GROCERY
        or getattr(item, "is_available", None) is False
        or getattr(item, "in_stock", None) is False
    ):
        return ()
    current = _amount(getattr(item, "price_rub", None))
    old = _amount(getattr(item, "old_price_rub", None))
    card = _amount(getattr(item, "card_price_rub", None))
    pct = _percent(getattr(item, "discount_percent", None))
    card_badge = card is not None and source in {"lenta", "magnit"}
    terms: list[DealTerms] = []
    # METRO defaults an absent is_promo to False. Only the parser can distinguish an
    # explicit contradiction; it invalidates the single-unit badge, not independent tiers.
    conflict = source == "metro" and getattr(item, "promo_denial", None) == "conflicting"
    if (
        current
        and not card_badge
        and not conflict
        and ((old and old > current) or pct or getattr(item, "is_promo", False) is True)
    ):
        clearance = source == "vkusvill" and _label(item, "promo_notice") == "Исчезающий вид"
        terms.append(
            DealTerms(
                promotion_type="clearance" if clearance else "direct_discount",
                campaign_name="Исчезающий вид" if clearance else None,
                old_price_rub=old,
                advertised_discount_pct=pct,
            )
        )
    scope = native_scope(source, item)
    if card and scope == "unknown":
        if card != _amount(getattr(item, "wholesale_price_rub", None)):
            terms.append(
                DealTerms(
                    conditional_price_rub=card, conditions="unverified_card_conditions", advertised_discount_pct=pct
                )
            )
    elif card and scope != "card_and_quantity":
        terms.append(
            _card(
                source, card, _label(item, "promo_condition"), pct if card_badge else None, old if card_badge else None
            )
        )
    if source in {"lavka", "yandex_eda"}:
        plus = _amount(getattr(item, "plus_price_rub", None))
        if plus:
            # Neither a Plus subscription alone nor a payment method alone is guaranteed to suffice.
            terms.append(DealTerms(conditional_price_rub=plus, conditions="plus_or_payment_method"))
        first = _amount(getattr(item, "first_order_price_rub", None))
        if first:
            terms.append(DealTerms(promotion_type="first_order", conditional_price_rub=first))
    terms.extend(_bulk(source, item))
    maximum = _amount(getattr(item, "max_order_qty", None))
    if maximum:
        terms = [term.model_copy(update={"max_quantity": maximum}) for term in terms]
    return tuple(terms)


# END_BLOCK_NATIVE_TERMS


# START_BLOCK_OBSERVER
def offer_candidate(offer: MarketOffer) -> DealCandidate:
    """Conservative fallback for ordinary facts. Never parse adapter notes to recover a lost price."""
    terms: list[DealTerms] = []
    native = _amount(offer.price_native)
    if native and offer.price_kind in {"card", "loyalty_card"}:
        terms.append(_card(offer.source, native, None))
    if native and offer.price_kind == "first_order":
        terms.append(DealTerms(promotion_type="first_order", conditional_price_rub=native))
    if native and offer.price_kind == "wholesale":
        terms.append(DealTerms(promotion_type="multi_buy", conditional_price_rub=native))
    plus = _amount(offer.price_with_subscription_rub) or (native if offer.price_kind == "subscription" else None)
    if plus:
        terms.append(DealTerms(conditional_price_rub=plus, conditions="plus_or_payment_method"))
    if offer.sale_terms.basis == "pack":
        for minimum, price in offer.sale_terms.online_tiers:
            count, amount = _amount(minimum), _amount(price)
            if count and count.is_integer() and count >= 2 and amount:
                terms.append(
                    DealTerms(
                        promotion_type="multi_buy",
                        min_quantity=count,
                        quantity_unit="pcs",
                        conditional_price_rub=amount,
                    )
                )
    return DealCandidate(offer, terms=tuple(terms))


_NATIVE: ContextVar[dict[int, DealCandidate] | None] = ContextVar("deal_native", default=None)


@contextmanager
def collect_native() -> Iterator[dict[int, DealCandidate]]:
    """One gather only. The child tasks inherit this request-local map, not any previous search."""
    records: dict[int, DealCandidate] = {}
    token = _NATIVE.set(records)
    try:
        yield records
    finally:
        _NATIVE.reset(token)
        records.clear()


def checkout_promotions(offer: MarketOffer, native: object) -> tuple[OfferPromotion, ...]:
    """Checkout uses the adapter row directly; deal evidence has separate binding checks below."""
    return native_promotions(
        offer,
        card_price_rub=getattr(native, "card_price_rub", None),
        promo_condition=getattr(native, "promo_condition", None),
        promotion_scope=native_scope(offer.source, native),
        wholesale_price_rub=getattr(native, "wholesale_price_rub", None),
        wholesale_min_qty=getattr(native, "wholesale_min_qty", None),
        first_order_price_rub=getattr(native, "first_order_price_rub", None),
    )


def _bound_promotions(offer: MarketOffer, item: object) -> tuple[OfferPromotion, ...]:
    """Use the same typed evidence as the checkout, never a card-like field or display label alone."""
    if not isinstance(item, BaseModel):
        return ()
    scope = native_scope(offer.source, item)
    card = getattr(item, "card_price_rub", None)
    wholesale = getattr(item, "wholesale_price_rub", None)
    if offer.source == "lenta":
        store = getattr(item, "store_id", None)
        if (
            type(store) is not int
            or store <= 0
            or str(store) != offer.store_key
            or not offer.product_id
            or getattr(item, "product_id", None) != offer.product_id
            or offer.variant_id
            or getattr(item, "price_rub", None) != offer.price_rub
            or getattr(item, "in_stock", None) is not offer.in_stock
            or (offer.sale_terms.basis == "pack" and getattr(item, "title", None) != offer.title)
            or any(
                expected is not None and getattr(item, field, None) != expected
                for field, expected in (
                    ("weight_g", offer.sale_terms.weight_g),
                    ("volume_ml", offer.sale_terms.volume_ml),
                )
            )
            or (offer.price_rub is None and offer.price_native != card)
            or (scope == "card" and wholesale is not None)
        ):
            return ()
    return native_promotions(
        offer,
        card_price_rub=card,
        promo_condition=getattr(item, "promo_condition", None),
        promotion_scope=scope,
        wholesale_price_rub=wholesale,
        wholesale_min_qty=getattr(item, "wholesale_min_qty", None),
        first_order_price_rub=getattr(item, "first_order_price_rub", None),
    )


def observe_native(offer: MarketOffer, item: object) -> None:
    """Grocery adapter hook immediately after append. No mutation, logging, refetch or raw item retention."""
    records = _NATIVE.get()
    if records is None:
        return
    terms = native_terms(offer.source, item)
    bound = _bound_promotions(offer, item) if any(t.conditional_price_rub for t in terms) else ()
    if offer.source == "lenta" and native_scope(offer.source, item) == "card":
        # Replayed public rows have lost promotion_scope and must remain unknown.
        rates = {p.unit_price_rub for p in bound if p.confirmed and p.loyalty_program == "lenta_card"}
        terms = tuple(
            t.model_copy(
                update={"promotion_type": "loyalty_price", "loyalty_program": "lenta_card", "conditions": None}
            )
            if t.conditions == "loyalty_or_subscription" and t.conditional_price_rub in rates
            else t
            for t in terms
        )
    # The candidate holds the original offer alive. Match by identity, never by list position or shared SKU.
    records[id(offer)] = DealCandidate(
        offer,
        terms=terms,
        bound_promotions=bound,
        promo_denial=getattr(item, "promo_denial", None) if offer.source == "metro" else None,
        gtin=normalize_gtin(getattr(item, "ean", None)),
        quote_unit=_label(item, "price_unit") or _label(item, "unit") or "",
        category=_label(item, "category") or _label(item, "section") or "",
    )


def receipt_status(info: OfferFreshness | None) -> bool | None:
    """A receipt can establish age, not card verification or eligibility."""
    if info is None:
        return None
    if (
        info.status in {"stale", "expired"}
        or info.price_status in {"stale", "expired"}
        or info.stock_status in {"stale", "expired"}
        or info.card_in_stock is False
        or info.verification_status in {"verification_failed", "verification_mismatch"}
    ):
        return False
    return True if info.status == info.price_status == "fresh" else None


# START_CONTRACT: transfer_native
# PURPOSE: Preserve the proof produced for a specific adapter object through annotation, never a SKU join.
# INPUTS: One source outcome, original rows and their one-to-one copies from annotate_offers.
# OUTPUTS: None. Only the new references remain visible to the active consumer, including watch scans.
# SIDE_EFFECTS: Updates the current collect_native scope only. No mutation of either batch.
# END_CONTRACT: transfer_native
def transfer_native(outcome: SourceOutcome, original: list[MarketOffer], annotated: list[MarketOffer]) -> None:
    records = _NATIVE.get()
    if not records:
        return
    for before, after in zip(original, annotated, strict=True):
        record = records.pop(id(before), None)
        if record is None or record.offer is not before or before.source != outcome.source:
            continue
        records[id(after)] = replace(
            record,
            offer=after,
            fresh=receipt_status(after.freshness),
            observed_at=outcome.observed_at,
            region=outcome.region,
            location=getattr(outcome, "location", None),
        )


def observed_candidate(native: dict[int, DealCandidate], offer: MarketOffer, outcome: SourceOutcome) -> DealCandidate:
    """The record holds its offer alive. Only transfer_native can move the binding to an annotated copy."""
    candidate = native.get(id(offer)) or offer_candidate(offer)
    return replace(
        candidate,
        observed_at=outcome.observed_at,
        region=outcome.region,
        location=getattr(outcome, "location", None),
    )


# END_BLOCK_OBSERVER
