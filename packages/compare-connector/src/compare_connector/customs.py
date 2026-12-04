"""Pure RF cross-border customs duty and landed-price calculations.

Deterministic and side-effect-free: every rule takes ``as_of: date`` and
``eur_rub_rate: float | None`` explicitly rather than reading the wall clock
or environment variables, and never fabricates an exchange rate.
"""
# START_MODULE_CONTRACT
# PURPOSE: Compute RF cross-border customs duty (pre-2027 EAEU 200 EUR / 15% + broker fee; 2027+ FZ No. 363-FZ 22% VAT),
#          validate EUR/RUB rates without fabrication, and apply landed-price enrichment for Ozon Global and AliExpress.
# SCOPE: Pure deterministic math and offer transformations; no I/O, no wall-clock reads, no environment reads.
# DEPENDS: compare_connector.models_output (MarketOffer); stdlib dataclasses, datetime, math.
# LINKS: M-COMPARE; M-COMPARE-CUSTOMS; M-COMPARE-DECIDE; R-COMPARE-LANDED-DUTY; R-OZON-CUSTOMS-DUTY; R-NO-FABRICATION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# CustomsDutyEstimate: Calculated duty, landed total and regime label.
# parse_eur_rub_rate: Validate a positive finite EUR/RUB rate without guessing.
# resolve_eur_rub_rate: Combine explicit parameter and env string with loud error/warning reporting.
# calculate_customs_duty: Pure pre-2027 / 2027+ customs duty calculation.
# ozon_duty_decision: Build Ozon Global landed estimate and warning from widget duty or fallback formula.
# apply_aliexpress_customs: Apply landed-price duty enrichment or unestimated warning to AliExpress offers.
# END_MODULE_MAP

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

from compare_connector.models_output import MarketOffer

# START_BLOCK_CUSTOMS_RULES
RF_2027_VAT_START = date(2027, 1, 1)
PRE_2027_THRESHOLD_EUR = 200.0
PRE_2027_DUTY_RATE = 0.15
DEFAULT_BROKER_FEE_RUB = 500.0
VAT_2027_RATE = 0.22

REGIME_OZON_ESTIMATE = "ozon_estimate"
REGIME_RF_PRE_2027 = "rf_pre_2027"
REGIME_RF_2027_VAT22 = "rf_2027_vat22"


@dataclass(frozen=True)
class CustomsDutyEstimate:
    """Duty, total landed price in roubles, and the regime that produced them."""

    duty_rub: float
    landed_price_rub: float
    regime: str


def _rub(amount: float) -> str:
    return f"{amount:,.0f}".replace(",", " ")


def _valid_non_negative(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0.0 else None


def parse_eur_rub_rate(raw: object) -> float | None:
    """Return a positive finite EUR/RUB float, or None for missing/invalid input."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            number = float(raw)
        except OverflowError:
            return None
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) and number > 0.0 else None


def resolve_eur_rub_rate(explicit: object, env_raw: str | None) -> tuple[float | None, str | None, str | None]:
    """Resolve explicit parameter over env string: returns (rate, bad_request_msg, env_warning)."""
    if explicit is not None:
        parsed = parse_eur_rub_rate(explicit)
        if parsed is None:
            return None, "eur_rub_rate must be a finite positive number", None
        return parsed, None, None
    if env_raw is not None and env_raw.strip():
        parsed = parse_eur_rub_rate(env_raw)
        if parsed is None:
            return (
                None,
                None,
                "invalid_eur_rub_rate: COMPARE_EUR_RUB_RATE must be a finite positive number; ignored",
            )
        return parsed, None, None
    return None, None, None


# START_CONTRACT: calculate_customs_duty
# PURPOSE: R-COMPARE-LANDED-DUTY.math: deterministic RF cross-border customs duty without wall-clock or fabricated rates.
# INPUTS: price_rub (>0 finite), as_of (explicit date), eur_rub_rate (required pre-2027, optional 2027+), broker_fee_rub (>=0).
# OUTPUTS: CustomsDutyEstimate(duty_rub, landed_price_rub, regime) or None when inputs are invalid or pre-2027 rate is missing.
# SIDE_EFFECTS: None.
def calculate_customs_duty(
    price_rub: float,
    *,
    as_of: date,
    eur_rub_rate: float | None = None,
    broker_fee_rub: float = DEFAULT_BROKER_FEE_RUB,
) -> CustomsDutyEstimate | None:
    """Calculate RF cross-border customs duty and landed price in roubles."""
    price = parse_eur_rub_rate(price_rub)
    broker = _valid_non_negative(broker_fee_rub)
    if price is None or broker is None:
        return None
    if as_of >= RF_2027_VAT_START:
        duty = round(price * VAT_2027_RATE, 2)
        landed = round(price + duty, 2)
        if not (math.isfinite(duty) and math.isfinite(landed)):
            return None
        return CustomsDutyEstimate(
            duty_rub=duty,
            landed_price_rub=landed,
            regime=REGIME_RF_2027_VAT22,
        )
    rate = parse_eur_rub_rate(eur_rub_rate)
    if rate is None:
        return None
    price_eur = price / rate
    if not math.isfinite(price_eur):
        return None
    if price_eur <= PRE_2027_THRESHOLD_EUR:
        return CustomsDutyEstimate(
            duty_rub=0.0,
            landed_price_rub=round(price, 2),
            regime=REGIME_RF_PRE_2027,
        )
    duty = round((price_eur - PRE_2027_THRESHOLD_EUR) * PRE_2027_DUTY_RATE * rate + broker, 2)
    landed = round(price + duty, 2)
    if not (math.isfinite(duty) and math.isfinite(landed)):
        return None
    return CustomsDutyEstimate(
        duty_rub=duty,
        landed_price_rub=landed,
        regime=REGIME_RF_PRE_2027,
    )


# END_CONTRACT: calculate_customs_duty
# END_BLOCK_CUSTOMS_RULES


# START_BLOCK_OFFER_ENRICHMENT
def ozon_duty_decision(
    sku: str,
    everyday: float,
    widget_duty: float | None,
    *,
    as_of: date,
    eur_rub_rate: float | None,
) -> tuple[CustomsDutyEstimate | None, str]:
    """Resolve an Ozon Global card's customs duty from Ozon's widget estimate or fallback RF formula."""
    label = f"ozon/{sku or '?'}"
    everyday_num = parse_eur_rub_rate(everyday)
    if everyday_num is None:
        return None, f"customs_duty: {label} checkout price is invalid; cannot estimate customs duty"
    valid_widget = parse_eur_rub_rate(widget_duty)
    if valid_widget is not None:
        duty = round(valid_widget, 2)
        landed = round(everyday_num + duty, 2)
        if math.isfinite(duty) and math.isfinite(landed):
            est = CustomsDutyEstimate(duty_rub=duty, landed_price_rub=landed, regime=REGIME_OZON_ESTIMATE)
            note = (
                f"info:customs_duty_included: {label}: checkout {_rub(everyday_num)} ₽ + ~{_rub(duty)} ₽ "
                f"customs duty ({REGIME_OZON_ESTIMATE}) = {_rub(landed)} ₽ landed"
            )
            return est, note
    rate = parse_eur_rub_rate(eur_rub_rate)
    calculated = calculate_customs_duty(everyday_num, as_of=as_of, eur_rub_rate=rate)
    if calculated is not None:
        if calculated.regime == REGIME_RF_2027_VAT22:
            rule_text = f"{REGIME_RF_2027_VAT22}: 0 EUR threshold, 22% VAT"
        else:
            rule_text = f"{REGIME_RF_PRE_2027}: 200 EUR threshold at {rate:g} RUB/EUR"
        note = (
            f"info:customs_duty_estimated: {label}: checkout {_rub(everyday_num)} ₽ + ~{_rub(calculated.duty_rub)} ₽ "
            f"customs duty ({rule_text}) = {_rub(calculated.landed_price_rub)} ₽ landed"
        )
        return calculated, note
    note = (
        f"customs_duty: {label} also needs a customs payment on delivery (amount not stated) "
        f"that its {_rub(everyday_num)} ₽ price leaves out, so it is not ranked; "
        "pass eur_rub_rate or set COMPARE_EUR_RUB_RATE to estimate"
    )
    return None, note


# START_CONTRACT: apply_aliexpress_customs
# PURPOSE: R-COMPARE-LANDED-DUTY.aliexpress: rank AliExpress cross-border offers by landed price when estimable, else warn honestly.
# INPUTS: Deduplicated MarketOffer list, explicit as_of date (None skips enrichment), optional eur_rub_rate.
# OUTPUTS: (updated_offers, compact_warnings) with at most one comparison-level customs warning.
# SIDE_EFFECTS: None; never mutates input offers.
def apply_aliexpress_customs(
    offers: list[MarketOffer],
    *,
    as_of: date | None,
    eur_rub_rate: float | None,
) -> tuple[list[MarketOffer], list[str]]:
    """Enrich priced AliExpress cross-border offers with estimated customs duty and landed price."""
    if as_of is None:
        return offers, []
    eligible = [
        offer
        for offer in offers
        if offer.source == "aliexpress"
        and offer.currency == "rub"
        and offer.price_rub is not None
        and offer.price_kind in (None, "", "regular")
        and offer.customs_regime is None
    ]
    if not eligible:
        return offers, []
    rate = parse_eur_rub_rate(eur_rub_rate)
    if as_of < RF_2027_VAT_START and rate is None:
        return offers, [
            f"customs_duty_unestimated: aliexpress: {len(eligible)} offer(s) may incur RF cross-border customs duty "
            "(>200 EUR); pass eur_rub_rate or set COMPARE_EUR_RUB_RATE to rank by landed price"
        ]
    eligible_ids = {id(offer) for offer in eligible}
    updated: list[MarketOffer] = []
    taxed = 0
    for offer in offers:
        if id(offer) not in eligible_ids or offer.price_rub is None:
            updated.append(offer)
            continue
        base = offer.price_rub
        est = calculate_customs_duty(base, as_of=as_of, eur_rub_rate=rate)
        if est is None:
            updated.append(offer)
            continue
        if est.duty_rub > 0:
            taxed += 1
        updated.append(
            offer.model_copy(
                update={
                    "price_rub": est.landed_price_rub,
                    "price_native": base,
                    "customs_duty_rub": est.duty_rub,
                    "landed_price_rub": est.landed_price_rub,
                    "customs_regime": est.regime,
                }
            )
        )
    if as_of >= RF_2027_VAT_START:
        warning = (
            f"info:customs_duty_estimated: aliexpress: {len(eligible)} offer(s) ranked by landed price "
            f"({REGIME_RF_2027_VAT22}: 0 EUR threshold, 22% VAT on full customs value)"
        )
    else:
        warning = (
            f"info:customs_duty_estimated: aliexpress: {len(eligible)} offer(s) ranked by landed price "
            f"({REGIME_RF_PRE_2027}: 200 EUR duty-free, 15% excess + {DEFAULT_BROKER_FEE_RUB:g} ₽ broker "
            f"at {rate:g} RUB/EUR; {taxed} above threshold)"
        )
    return updated, [warning]


# END_CONTRACT: apply_aliexpress_customs
# END_BLOCK_OFFER_ENRICHMENT
