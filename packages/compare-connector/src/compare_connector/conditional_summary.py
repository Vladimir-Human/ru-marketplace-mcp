"""Complementary conditional, loyalty and bulk effective-price summary.

Scans marketplace offers carrying conditional pricing (WB Wallet, Ozon Card,
ON-club/KNS Club/M.Club, Yandex Pay, subscriptions, wholesale, bonus, or a
``price_native`` below everyday ``price_rub``) and reports the cheapest
conditional option alongside the everyday winner with explicit caveats.

STRICTLY complementary: never mutates or reorders offers, never alters
everyday ``price_rub`` ranking, never mixes foreign currencies or out-of-stock
listings, and reports ``savings_vs_everyday_rub`` strictly when positive.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-COMPARE-CONDITIONAL-SUMMARY: compute a transparent, non-mutating summary of conditional/loyalty/bulk
#          savings alongside everyday RUB ranking while strictly excluding OOS, non-RUB and invalid numeric values.
# SCOPE: Pure stdlib math and read-only offer inspection; no network, no browser, no disk I/O, no stdout writes.
# DEPENDS: stdlib collections.abc, dataclasses, math, typing.
# LINKS: M-COMPARE; M-COMPARE-CONDITIONAL-SUMMARY; M-COMPARE-DECIDE; R-COMPARE-CONDITIONAL-SUMMARY;
#        R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION; R-YANDEX-PAY-WORDING.text.
# KEYWORDS: first order, grocery discounts, Yandex Pay, ambiguous subscription.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# EverydayOfferRef: Compact reference to the everyday RUB baseline offer.
# ConditionalOfferSummary: One qualifying conditional offer with label, savings (>0 or None) and caveat.
# ConditionalSavingsSummary: Complementary summary with everyday/conditional winners, exclusion counts and caveat.
# format_condition_label: Name only known conditions; the grocery subscription field can represent several offers.
# summarize_conditional_savings: Scan offers read-only and compute conditional savings without altering ranking.
# END_MODULE_MAP

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "ConditionalOfferSummary",
    "ConditionalSavingsSummary",
    "EverydayOfferRef",
    "format_condition_label",
    "summarize_conditional_savings",
]

_REGULAR_KINDS: frozenset[str] = frozenset({"", "regular", "everyday"})
_CONDITIONAL_KINDS: frozenset[str] = frozenset(
    {
        "wallet",
        "wb_wallet",
        "card",
        "ozon_card",
        "club",
        "loyalty",
        "subscription",
        "yandex_pay",
        "wholesale",
        "bonus",
        "cash",
        "superprice",
        "prepayment",
        "coupon",
        "first_order",
        "conditional",
    }
)

# START_BLOCK_DATA_MODELS


@dataclass(frozen=True)
class EverydayOfferRef:
    """Reference to the everyday RUB baseline used for savings comparison."""

    source: str
    product_id: str
    title: str
    price_rub: float


@dataclass(frozen=True)
class ConditionalOfferSummary:
    """One conditional/loyalty/bulk offer with explicit savings and caveat."""

    source: str
    product_id: str
    title: str
    price_kind: str
    condition_label: str
    conditional_price_rub: float
    everyday_offer_price_rub: float | None
    savings_vs_everyday_rub: float | None
    savings_pct: float | None
    caveat: str


@dataclass(frozen=True)
class ConditionalSavingsSummary:
    """Strictly complementary conditional savings summary alongside everyday winners."""

    everyday_cheapest: EverydayOfferRef | None
    conditional_cheapest: ConditionalOfferSummary | None
    all_conditional_offers: tuple[ConditionalOfferSummary, ...]
    skipped_oos: int = 0
    skipped_non_rub: int = 0
    skipped_invalid: int = 0
    caveat: str = ""


# END_BLOCK_DATA_MODELS


# START_BLOCK_HELPERS
def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _valid_positive_price(value: Any) -> float | None:
    """Return a finite positive float, rejecting bool, None, NaN, inf, <=0 and overflow."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0.0 else None


def _norm_currency(offer: Any) -> str:
    raw = _get_field(offer, "currency", "rub")
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower()


def _norm_price_kind(offer: Any) -> str:
    raw = _get_field(offer, "price_kind", None)
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower()


def _is_excluded_stock(offer: Any, *, in_stock_only: bool) -> bool:
    in_stock = _get_field(offer, "in_stock", None)
    if in_stock is False:
        return True
    return in_stock_only and in_stock is not True


def format_condition_label(source: str, price_kind: str) -> str:
    """Turn ``(source, price_kind)`` into an explicit buyer-facing condition label."""
    src = (source or "").strip().lower()
    kind = (price_kind or "").strip().lower()
    if kind in {"wallet", "wb_wallet"}:
        return "WB Wallet" if (src == "wildberries" or kind == "wb_wallet") else "marketplace wallet"
    if kind in {"card", "ozon_card"}:
        return "Ozon Card" if (src == "ozon" or kind == "ozon_card") else "marketplace card"
    if kind in {"club", "loyalty"}:
        if src == "onlinetrade":
            return "ON-club"
        if src == "kns":
            return "KNS Club"
        if src in {"mvideo", "eldorado"}:
            return "M.Club"
        return "loyalty program" if kind == "loyalty" else "club membership"
    if kind == "subscription" and src in {"yandex_eda", "lavka"}:
        # The legacy amount combines Plus/Pay and, on Eda, first-order prices.
        return "unspecified conditions"
    if kind in {"subscription", "yandex_pay"}:
        return "Yandex Pay" if (src == "yandex_market" or kind == "yandex_pay") else "paid subscription"
    if kind == "prepayment":
        return "NIX prepayment" if src == "nix" else "prepayment"
    if kind == "wholesale":
        return "wholesale / bulk order"
    if kind == "bonus":
        return "loyalty bonus / cashback"
    if kind == "cash":
        return "cash payment"
    if kind == "superprice":
        return "NIX Superprice" if src == "nix" else "conditional superprice"
    if kind == "coupon":
        return "promo coupon"
    if kind == "first_order":
        return "first-order promo"
    if kind == "conditional":
        return "conditional discount"
    return kind or "conditional discount"


def _resolve_everyday_baseline(
    offers: Sequence[Any],
    everyday_cheapest: Any,
    *,
    in_stock_only: bool,
) -> EverydayOfferRef | None:
    if everyday_cheapest is not None:
        if isinstance(everyday_cheapest, (int, float)) and not isinstance(everyday_cheapest, bool):
            numeric = _valid_positive_price(everyday_cheapest)
            return EverydayOfferRef(source="", product_id="", title="", price_rub=numeric) if numeric else None
        if isinstance(everyday_cheapest, bool):
            return None
        if _norm_currency(everyday_cheapest) != "rub" or _is_excluded_stock(
            everyday_cheapest, in_stock_only=in_stock_only
        ):
            return None
        if _norm_price_kind(everyday_cheapest) not in _REGULAR_KINDS:
            return None
        price = _valid_positive_price(_get_field(everyday_cheapest, "price_rub"))
        if price is None:
            return None
        return EverydayOfferRef(
            source=str(_get_field(everyday_cheapest, "source") or ""),
            product_id=str(_get_field(everyday_cheapest, "product_id") or ""),
            title=str(_get_field(everyday_cheapest, "title") or ""),
            price_rub=price,
        )

    best: EverydayOfferRef | None = None
    for offer in offers:
        if offer is None or _norm_currency(offer) != "rub" or _is_excluded_stock(offer, in_stock_only=in_stock_only):
            continue
        if _norm_price_kind(offer) not in _REGULAR_KINDS:
            continue
        price = _valid_positive_price(_get_field(offer, "price_rub"))
        if price is None:
            continue
        if best is None or price < best.price_rub:
            best = EverydayOfferRef(
                source=str(_get_field(offer, "source") or ""),
                product_id=str(_get_field(offer, "product_id") or ""),
                title=str(_get_field(offer, "title") or ""),
                price_rub=price,
            )
    return best


def _has_customs_context(offer: Any) -> bool:
    """True when the offer carries cross-border customs fields so price_native is pre-duty, not a discount."""
    if _get_field(offer, "customs_duty_rub") is not None or _get_field(offer, "landed_price_rub") is not None:
        return True
    regime = _get_field(offer, "customs_regime")
    return isinstance(regime, str) and bool(regime.strip())


def _extract_offer_conditional_candidates(offer: Any) -> tuple[list[tuple[float, str]], int]:
    """Return ``([(conditional_price, price_kind), ...], invalid_count)`` for one RUB in-stock offer."""
    candidates: list[tuple[float, str]] = []
    invalid = 0
    kind = _norm_price_kind(offer)
    raw_everyday = _get_field(offer, "price_rub")
    raw_native = _get_field(offer, "price_native")
    raw_sub = _get_field(offer, "price_with_subscription_rub")

    everyday = _valid_positive_price(raw_everyday)
    native = _valid_positive_price(raw_native)
    sub = _valid_positive_price(raw_sub)

    if kind in _CONDITIONAL_KINDS:
        if native is not None:
            candidates.append((native, kind))
        else:
            invalid += 1
    elif kind in _REGULAR_KINDS:
        if not _has_customs_context(offer) and native is not None and everyday is not None and native < everyday:
            candidates.append((native, "conditional"))
        elif raw_native is not None and native is None:
            invalid += 1
    else:
        # Non-conditional price kinds (e.g. aggregator_min, foreign, range_min) are never discounts.
        return [], 0

    if raw_sub is not None:
        if sub is None:
            invalid += 1
        elif everyday is None or sub < everyday:
            candidates.append((sub, "subscription"))

    return candidates, invalid


def _build_caveat(
    label: str,
    conditional_price: float,
    everyday_price: float | None,
    savings: float | None,
    savings_pct: float | None,
) -> str:
    if everyday_price is None or savings is None or savings_pct is None:
        return (
            f"Requires {label} ({conditional_price:g} ₽) — no everyday RUB price was found; "
            f"excluded from everyday ranking."
        )
    return (
        f"Requires {label} ({conditional_price:g} ₽ vs everyday {everyday_price:g} ₽, "
        f"saves {savings:g} ₽ / {savings_pct:g}%) — excluded from everyday ranking; "
        f"buyers without this condition pay the everyday price."
    )


# END_BLOCK_HELPERS


# START_BLOCK_SUMMARY_ENGINE
# START_CONTRACT: summarize_conditional_savings
# PURPOSE: R-COMPARE-CONDITIONAL-SUMMARY: produce complementary conditional/loyalty/bulk savings without changing ranking.
# INPUTS: Sequence of offers (MarketOffer or Mapping), optional everyday_cheapest baseline (offer or RUB float), in_stock_only flag.
# OUTPUTS: ConditionalSavingsSummary with everyday_cheapest, conditional_cheapest (savings > 0 only when baseline exists) and caveat.
# SIDE_EFFECTS: None; input sequence and offer objects are never mutated.
def summarize_conditional_savings(
    offers: Sequence[Any],
    everyday_cheapest: Any = None,
    *,
    in_stock_only: bool = False,
) -> ConditionalSavingsSummary:
    """Summarize conditional/loyalty/bulk prices alongside everyday RUB offers without altering ranking."""
    everyday_ref = _resolve_everyday_baseline(offers, everyday_cheapest, in_stock_only=in_stock_only)
    skipped_oos = 0
    skipped_non_rub = 0
    skipped_invalid = 0
    qualifying: list[tuple[float, int, ConditionalOfferSummary]] = []

    for idx, offer in enumerate(offers):
        if offer is None:
            skipped_invalid += 1
            continue
        if _norm_currency(offer) != "rub":
            skipped_non_rub += 1
            continue
        if _is_excluded_stock(offer, in_stock_only=in_stock_only):
            skipped_oos += 1
            continue

        candidates, invalid_count = _extract_offer_conditional_candidates(offer)
        skipped_invalid += invalid_count
        if not candidates:
            continue

        source = str(_get_field(offer, "source") or "")
        product_id = str(_get_field(offer, "product_id") or "")
        title = str(_get_field(offer, "title") or "")
        offer_everyday = _valid_positive_price(_get_field(offer, "price_rub"))

        for cond_price, kind in candidates:
            if everyday_ref is not None:
                savings = round(everyday_ref.price_rub - cond_price, 2)
                if savings <= 0.0:
                    continue
                savings_pct: float | None = round((savings / everyday_ref.price_rub) * 100.0, 1)
                savings_out: float | None = savings
                baseline_price: float | None = everyday_ref.price_rub
            else:
                savings_out = None
                savings_pct = None
                baseline_price = None

            label = format_condition_label(source, kind)
            caveat = _build_caveat(label, cond_price, baseline_price, savings_out, savings_pct)
            qualifying.append(
                (
                    cond_price,
                    idx,
                    ConditionalOfferSummary(
                        source=source,
                        product_id=product_id,
                        title=title,
                        price_kind=kind,
                        condition_label=label,
                        conditional_price_rub=cond_price,
                        everyday_offer_price_rub=offer_everyday,
                        savings_vs_everyday_rub=savings_out,
                        savings_pct=savings_pct,
                        caveat=caveat,
                    ),
                )
            )

    qualifying.sort(key=lambda item: (item[0], item[1]))
    ordered = tuple(item[2] for item in qualifying)
    cheapest_cond = ordered[0] if ordered else None

    return ConditionalSavingsSummary(
        everyday_cheapest=everyday_ref,
        conditional_cheapest=cheapest_cond,
        all_conditional_offers=ordered,
        skipped_oos=skipped_oos,
        skipped_non_rub=skipped_non_rub,
        skipped_invalid=skipped_invalid,
        caveat=cheapest_cond.caveat if cheapest_cond is not None else "",
    )


# END_CONTRACT: summarize_conditional_savings
# END_BLOCK_SUMMARY_ENGINE
