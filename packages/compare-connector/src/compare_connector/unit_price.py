"""Pure deterministic unit-price & shrinkflation engine for compare-connector.

Extracts explicit weight (kg), volume (l) and pack count (pcs) from product
titles and queries — including multipacks like ``6 × 0.5 л`` or ``12x85 г`` —
while strictly ignoring non-quantity tech specs (``5G``, ``2.4 ГГц``, ``128 ГБ``,
``100 Вт``, ``1000 гц``, ``2000 мАч``, ``5600G``), weight ranges (``0-18 кг``,
``11-16 кг``, ``до 7 кг``), model years (``2025 г.``) and ambiguous multi-size
listings (``250 г / 500 г``).

Nothing in this module performs I/O, network access or waits: it is on the
architecture gate's pure list.
"""
# START_MODULE_CONTRACT
# PURPOSE: Extract explicit package weight/volume/pack-count quantities, check positive-evidence quantity conflicts,
#          enrich MarketOffer rows with unit_price_rub/unit_price_unit/package_quantity without fabrication,
#          and rank offers by unit price within one compatible unit family with honest warnings.
# SCOPE: Pure text parsing, math and offer transformations; no I/O, no network, no browser, no stdout.
# REQUIREMENTS: R-COMPARE-UNIT-PRICE; R-NO-FABRICATION.
# DEPENDS: compare_connector.models_output (MarketOffer); stdlib collections.abc, dataclasses, math, re, typing, unicodedata.
# LINKS: M-COMPARE-UNIT-PRICE; M-COMPARE-DECIDE; M-COMPARE; R-COMPARE-UNIT-PRICE; R-NO-FABRICATION.
#        R-COMPARE-BASKET.lines; M-ADAPTERS-GROCERY.
# KEYWORDS: range endpoints, conflicting labels, native rate, shrinkflation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# QuantitySpec: Canonical positive package quantity and unit ('kg', 'l', or 'pcs').
# extract_quantities: Parse unambiguous weight, volume and pack-count quantities keyed by unit family.
# uncertain_pack_size: Do not infer a fixed pack from a range or approximate measure in a basket plan.
# extract_quantity: Pick the primary QuantitySpec (respecting optional preferred_unit), or None.
# strip_quantity_tokens: Blank valid quantity expressions before model-token extraction so '1 кг' matches '1000 г'.
# quantities_conflict: Positive-evidence-on-both-sides quantity contradiction check across shared unit families.
# format_quantities: Compact sorted label for identity_mismatch warnings.
# enrich_offers_unit_price: Keep native rates and never restore a rejected pack size from its title.
# rank_offers_by_unit_price: Rank eligible RUB offers by unit_price_rub within one unit family with warnings.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from compare_connector.models_output import MarketOffer

UnitName = Literal["kg", "l", "pcs"]
SortBy = Literal["price", "unit_price"]

UNIT_PRIORITY: tuple[UnitName, ...] = ("kg", "l", "pcs")
_VALID_UNITS = frozenset(UNIT_PRIORITY)
_QUANTITY_REL_TOL = 1e-3
_QUANTITY_ABS_TOL = 1e-6
_MAX_MULTIPACK_COUNT = 1000

__all__ = [
    "UNIT_PRIORITY",
    "QuantitySpec",
    "SortBy",
    "UnitName",
    "enrich_offers_unit_price",
    "extract_quantities",
    "extract_quantity",
    "format_quantities",
    "quantities_conflict",
    "rank_offers_by_unit_price",
    "strip_quantity_tokens",
    "uncertain_pack_size",
]


@dataclass(frozen=True)
class QuantitySpec:
    """Normalized positive package quantity in canonical unit ('kg', 'l', or 'pcs')."""

    quantity: float
    unit: UnitName


# START_BLOCK_EXTRACTION_PATTERNS
_EDGE = "0-9a-zа-яё"
_NUM = r"(?:\d{1,12}(?:[.,]\d{1,6})?)"
_INT = r"(?:[1-9]\d{0,3})"
_INVISIBLE_FORMAT_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]+")

_UNIT_MAP: dict[str, tuple[UnitName, float]] = {
    "кг": ("kg", 1.0),
    "килограмм": ("kg", 1.0),
    "килограмма": ("kg", 1.0),
    "килограммов": ("kg", 1.0),
    "kg": ("kg", 1.0),
    "г": ("kg", 0.001),
    "гр": ("kg", 0.001),
    "грамм": ("kg", 0.001),
    "грамма": ("kg", 0.001),
    "граммов": ("kg", 0.001),
    "g": ("kg", 0.001),
    "gr": ("kg", 0.001),
    "gram": ("kg", 0.001),
    "grams": ("kg", 0.001),
    "л": ("l", 1.0),
    "литр": ("l", 1.0),
    "литра": ("l", 1.0),
    "литров": ("l", 1.0),
    "l": ("l", 1.0),
    "мл": ("l", 0.001),
    "ml": ("l", 0.001),
    "шт": ("pcs", 1.0),
    "штук": ("pcs", 1.0),
    "штуки": ("pcs", 1.0),
    "штука": ("pcs", 1.0),
    "pcs": ("pcs", 1.0),
    "pc": ("pcs", 1.0),
    "таб": ("pcs", 1.0),
    "табл": ("pcs", 1.0),
    "таблеток": ("pcs", 1.0),
    "таблетки": ("pcs", 1.0),
    "таблетка": ("pcs", 1.0),
    "капс": ("pcs", 1.0),
    "капсул": ("pcs", 1.0),
    "капсулы": ("pcs", 1.0),
    "капсула": ("pcs", 1.0),
    "рул": ("pcs", 1.0),
    "рулон": ("pcs", 1.0),
    "рулона": ("pcs", 1.0),
    "рулонов": ("pcs", 1.0),
}

_UNIT_ALT = "|".join(re.escape(unit) for unit in sorted(_UNIT_MAP, key=len, reverse=True))
_PACK_CONTAINER = (
    r"(?:шт|уп|упак(?:ов(?:ок|ки|ка))?|пач(?:ек|ки|ка)?|пакет(?:ик(?:ов|и|а)?|ов|а)?|"
    r"бут(?:ылок|ылки|ылка)?|бан(?:ок|ки|ка)?|рул(?:он(?:ов|а)?)?)"
)

_MULTIPACK_COUNT_FIRST = re.compile(
    rf"(?<![{_EDGE}])(?P<count>{_INT})(?:\s{{0,4}}{_PACK_CONTAINER}\.?)?\s{{0,4}}[x×х*]\s{{0,4}}"
    rf"(?P<num>{_NUM})(?P<gap>\s{{0,4}})(?P<unit>{_UNIT_ALT})(?P<dot>\.(?![{_EDGE}]))?(?![{_EDGE}])",
    re.IGNORECASE,
)
_MULTIPACK_PO = re.compile(
    rf"(?<![{_EDGE}])(?P<count>{_INT})(?:\s{{0,4}}{_PACK_CONTAINER}\.?)?\s{{1,4}}по\s{{1,4}}"
    rf"(?P<num>{_NUM})(?P<gap>\s{{0,4}})(?P<unit>{_UNIT_ALT})(?P<dot>\.(?![{_EDGE}]))?(?![{_EDGE}])",
    re.IGNORECASE,
)
_MULTIPACK_UNIT_FIRST = re.compile(
    rf"(?<![{_EDGE}])(?P<num>{_NUM})(?P<gap>\s{{0,4}})(?P<unit>{_UNIT_ALT})(?P<dot>\.(?![{_EDGE}]))?"
    rf"\s{{0,4}}[x×х*]\s{{0,4}}(?P<count>{_INT})(?:\s{{0,4}}{_PACK_CONTAINER}\.?)?(?![{_EDGE}])",
    re.IGNORECASE,
)
_SINGLE_QTY = re.compile(
    rf"(?<![{_EDGE}])(?P<num>{_NUM})(?P<gap>\s{{0,4}})(?P<unit>{_UNIT_ALT})(?P<dot>\.(?![{_EDGE}]))?(?![{_EDGE}])",
    re.IGNORECASE,
)

# Guard against weight/capacity ranges ("0-18 кг", "11-16 кг", "до 7 кг", "нагрузка до 120 кг").
# NFKC expands a single ellipsis to three dots. The optional abbreviation dot
# on a preceding unit may already have consumed the first of them.
_RANGE_BEFORE = re.compile(rf"\d\s*(?:(?:{_UNIT_ALT}|%)\.?)?\s*(?:[-–—]|\.{{2,}}|…)\s*$", re.IGNORECASE)
_CAPACITY_BEFORE = re.compile(
    rf"(?<![{_EDGE}])(?:до|от|макс(?:имальн\w*)?|нагрузк\w*|выдержива\w*|загрузк\w*|грузопод[ъь][её]мност\w*|весом\s+до)\s+$",
    re.IGNORECASE,
)
_RANGE_AFTER = re.compile(
    rf"\s*(?:[-–—]\s*{_NUM}\s*(?:{_UNIT_ALT})(?![{_EDGE}])|(?:\.{{2,}}|…)\s*\d|и\s+(?:выше|ниже|более|менее|больше|меньше)\b)",
    re.IGNORECASE,
)
_BOUND_BEFORE = re.compile(r"(?:[<>≤≥]|\b(?:не|менее|более|меньше|больше)\s+)\s*$", re.IGNORECASE)
_YEAR_V_AFTER = re.compile(rf"^\.?\s*в\.?(?![{_EDGE}])", re.IGNORECASE)
_HORSEPOWER_AFTER = re.compile(rf"^\.?\s*с(?:\.|(?![{_EDGE}]))", re.IGNORECASE)
_COMPOUND_DENOM_AFTER = re.compile(
    rf"^\s*/\s*(?:[a-zа-яё]|{_NUM}\s*(?:ч(?:ас\w*)?|мин\w*|сек\w*|сут\w*|дн\w*|км|м[23]?|см[23]?)(?![{_EDGE}]))",
    re.IGNORECASE,
)

# Single-letter attached Latin 'g'/'G' tech specs (cellular bands & memory/VRAM powers).
_TECH_ATTACHED_G_NUMS = frozenset(
    {"2", "3", "4", "5", "6", "2.4", "5.8", "8", "12", "16", "24", "32", "48", "64", "96", "128", "256", "512"}
)


def _clean_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        return ""
    stripped = _INVISIBLE_FORMAT_RE.sub("", value)
    return unicodedata.normalize("NFKC", stripped)


def _parse_positive(raw: str) -> float | None:
    try:
        number = float(raw.replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _is_false_positive(
    text: str,
    start: int,
    end: int,
    raw_num: str,
    gap: str,
    raw_unit: str,
    dot: str | None,
) -> bool:
    before = text[max(0, start - 64) : start]
    after = text[end : end + 48]
    if (
        _RANGE_BEFORE.search(before)
        or _BOUND_BEFORE.search(before)
        or _CAPACITY_BEFORE.search(before)
        or _RANGE_AFTER.match(after)
        or _COMPOUND_DENOM_AFTER.match(after)
    ):
        return True

    unit_lower = raw_unit.lower()
    norm_num = raw_num.replace(",", ".")

    # Horsepower ("3.5 л.с.", "7 л. с.") must not parse as litres while keeping "1 л с крышкой".
    if unit_lower == "л" and (dot or after.startswith(".")) and _HORSEPOWER_AFTER.match(after):
        return True

    # Attached single-letter Latin 'g'/'G': ignore 5G/4G/2.4G, 12G/128G, Ryzen 5600G/8500G/3000G, etc.
    if unit_lower == "g" and not gap:
        if norm_num in _TECH_ATTACHED_G_NUMS:
            return True
        if raw_unit == "G":
            has_lower = any(ch.islower() for ch in text)
            if has_lower:
                return True
            if norm_num.isdigit() and len(norm_num) <= 9 and int(norm_num) >= 2000:
                return True

    # Attached uppercase 'PC' (e.g. Intel core spec '6PC+8EC') is not a piece count.
    if unit_lower == "pc" and raw_unit == "PC" and not gap:
        return True

    # Single-letter Cyrillic 'г': ignore years like "2024 г.", "2025 г", "2000 г.в.".
    if unit_lower == "г" and norm_num.isdigit() and len(norm_num) == 4:
        year = int(norm_num)
        if 1950 <= year <= 2099 and (year != 2000 or dot or _YEAR_V_AFTER.match(after)):
            return True

    return False


def _scan_quantity_matches(text: str) -> list[tuple[int, int, UnitName, float]]:
    """Return all validated (start, end, unit, normalized_value) spans in ``text``."""
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    masked = list(cleaned)
    found: list[tuple[int, int, UnitName, float]] = []

    def _blank(start: int, end: int) -> None:
        for idx in range(start, end):
            masked[idx] = " "

    for pattern in (_MULTIPACK_COUNT_FIRST, _MULTIPACK_PO, _MULTIPACK_UNIT_FIRST):
        current = "".join(masked)
        for match in pattern.finditer(current):
            count = int(match.group("count"))
            if count < 1 or count > _MAX_MULTIPACK_COUNT:
                continue
            raw_num = match.group("num")
            raw_unit = match.group("unit")
            amount = _parse_positive(raw_num)
            if amount is None:
                continue
            if _is_false_positive(
                cleaned,
                match.start(),
                match.end(),
                raw_num,
                match.group("gap"),
                raw_unit,
                match.group("dot"),
            ):
                continue
            unit, factor = _UNIT_MAP[raw_unit.lower()]
            total = round(count * amount * factor, 6)
            if math.isfinite(total) and total > 0:
                found.append((match.start(), match.end(), unit, total))
                _blank(match.start(), match.end())

    current = "".join(masked)
    for match in _SINGLE_QTY.finditer(current):
        raw_num = match.group("num")
        raw_unit = match.group("unit")
        amount = _parse_positive(raw_num)
        if amount is None:
            continue
        if _is_false_positive(
            cleaned,
            match.start(),
            match.end(),
            raw_num,
            match.group("gap"),
            raw_unit,
            match.group("dot"),
        ):
            continue
        unit, factor = _UNIT_MAP[raw_unit.lower()]
        total = round(amount * factor, 6)
        if math.isfinite(total) and total > 0:
            found.append((match.start(), match.end(), unit, total))

    return found


# END_BLOCK_EXTRACTION_PATTERNS


# START_BLOCK_PUBLIC_EXTRACTION_AND_CONFLICT
def extract_quantities(value: Any) -> dict[UnitName, float]:
    """Return unambiguous canonical quantities keyed by unit family ('kg', 'l', 'pcs').

    Equivalent repeats in one title (``1 кг (1000 г)``) collapse to one value.
    Contradicting values in the same unit family (``250 г / 500 г``) are omitted
    so no unit price or conflict is guessed from an ambiguous multi-size listing.
    """
    grouped: dict[UnitName, list[float]] = {}
    for _start, _end, unit, amount in _scan_quantity_matches(_clean_text(value)):
        grouped.setdefault(unit, []).append(amount)

    resolved: dict[UnitName, float] = {}
    for unit, values in grouped.items():
        first = values[0]
        if all(math.isclose(v, first, rel_tol=_QUANTITY_REL_TOL, abs_tol=_QUANTITY_ABS_TOL) for v in values[1:]):
            resolved[unit] = first
    return resolved


def extract_quantity(value: Any, *, preferred_unit: UnitName | None = None) -> QuantitySpec | None:
    """Return the primary unambiguous QuantitySpec for text, or None when absent/ambiguous."""
    quantities = extract_quantities(value)
    if not quantities:
        return None
    if preferred_unit is not None and preferred_unit in quantities:
        return QuantitySpec(quantity=quantities[preferred_unit], unit=preferred_unit)
    for unit in UNIT_PRIORITY:
        if unit in quantities:
            return QuantitySpec(quantity=quantities[unit], unit=unit)
    return None


# A native adapter may have taken just the final number in a range. A caller pricing an exact amount
# must not turn that number back into a fixed pack after the common extraction declined it.
_APPROX_BEFORE = re.compile(
    rf"(?:[≈~<>≤≥]|\b(?:около|примерно|приблизительно|ориентировочно|менее|более|или|либо|about|approx\.?|up to)"
    rf"|\d\s*(?:(?:{_UNIT_ALT})\.?)?\s*[/–—-])\s*$",
    re.IGNORECASE,
)


def uncertain_pack_size(title: str) -> bool:
    """Reject estimates, bounds, alternatives and ambiguous measures for fixed-amount plans only."""
    text = _clean_text(title)
    has_measure = False
    for match in _SINGLE_QTY.finditer(text):
        has_measure = True
        before = text[max(0, match.start() - 64) : match.start()]
        if (
            _RANGE_BEFORE.search(before)
            or _CAPACITY_BEFORE.search(before)
            or _BOUND_BEFORE.search(before)
            or _APPROX_BEFORE.search(before)
            or _RANGE_AFTER.match(text[match.end() :])
        ):
            return True
    return has_measure and not extract_quantities(text)


def strip_quantity_tokens(text: str) -> str:
    """Replace validated quantity expressions with spaces so model tokens ignore '1 кг' vs '1000 г'."""
    cleaned = _clean_text(text)
    if not cleaned:
        return ""
    matches = _scan_quantity_matches(cleaned)
    if not matches:
        return cleaned
    chars = list(cleaned)
    for start, end, _unit, _amount in matches:
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


def quantities_conflict(
    asked: Mapping[UnitName, float] | str,
    stated: Mapping[UnitName, float] | str,
) -> bool:
    """Positive-evidence-on-both-sides quantity contradiction across shared unit families.

    Abstains whenever either side omits a unit family; returns True when both sides
    explicitly state a quantity in the same unit family ('kg', 'l', or 'pcs') and
    their normalized values differ beyond floating-point tolerance.
    """
    left = extract_quantities(asked) if isinstance(asked, str) else asked
    right = extract_quantities(stated) if isinstance(stated, str) else stated
    if not (left and right):
        return False
    for unit in left.keys() & right.keys():
        if not math.isclose(left[unit], right[unit], rel_tol=_QUANTITY_REL_TOL, abs_tol=_QUANTITY_ABS_TOL):
            return True
    return False


def format_quantities(quantities: Mapping[UnitName, float] | Iterable[Mapping[UnitName, float]]) -> str:
    """Format one or several quantity maps compactly for identity_mismatch warnings."""
    items: list[tuple[UnitName, float]] = []
    if isinstance(quantities, Mapping):
        items.extend(quantities.items())
    else:
        for group in quantities:
            items.extend(group.items())
    seen: list[tuple[UnitName, float]] = []
    for unit, val in sorted(items, key=lambda pair: (UNIT_PRIORITY.index(pair[0]), pair[1])):
        if not any(
            u == unit and math.isclose(v, val, rel_tol=_QUANTITY_REL_TOL, abs_tol=_QUANTITY_ABS_TOL) for u, v in seen
        ):
            seen.append((unit, val))
    return "/".join(f"{val:g} {unit}" for unit, val in seen)


# END_BLOCK_PUBLIC_EXTRACTION_AND_CONFLICT


# START_BLOCK_OFFER_ENRICHMENT_AND_RANKING
def _valid_positive(value: float | None) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        num = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(num) and num > 0


def _everyday_ruble(offer: MarketOffer) -> bool:
    return _valid_positive(offer.price_rub) and offer.currency == "rub" and offer.price_kind in (None, "", "regular")


# START_CONTRACT: enrich_offers_unit_price
# PURPOSE: R-COMPARE-UNIT-PRICE.offer-fields: populate package_quantity, unit_price_unit and unit_price_rub without fabrication.
# INPUTS: Offer list and optional preferred_unit (from query) when an offer states multiple unit families.
# OUTPUTS: Preserve native rates; derive unit fields only for an unambiguous title quantity.
# SIDE_EFFECTS: None; never mutates input offers.
def enrich_offers_unit_price(
    offers: list[MarketOffer],
    *,
    preferred_unit: UnitName | None = None,
) -> list[MarketOffer]:
    """Populate optional unit_price_rub, unit_price_unit and package_quantity from explicit offer titles."""
    enriched: list[MarketOffer] = []
    for offer in offers:
        preset_unit = offer.unit_price_unit if offer.unit_price_unit in _VALID_UNITS else None
        preset_unit_price = offer.unit_price_rub if (_valid_positive(offer.unit_price_rub) and preset_unit) else None
        qty: float | None = offer.package_quantity if _valid_positive(offer.package_quantity) else None
        unit: str | None = preset_unit

        if (qty is None or unit is None) and not offer.sale_terms.ambiguous_pack:
            spec = extract_quantity(offer.title, preferred_unit=preferred_unit)
            if spec is not None:
                if unit is None:
                    qty, unit = spec.quantity, spec.unit
                elif spec.unit == unit and qty is None:
                    qty = spec.quantity
            elif preset_unit_price is None:
                qty, unit = None, None

        unit_price: float | None = preset_unit_price
        if (
            unit_price is None
            and qty is not None
            and unit is not None
            and _everyday_ruble(offer)
            and offer.price_rub is not None
        ):
            computed = round(offer.price_rub / qty, 2)
            if math.isfinite(computed) and computed > 0:
                unit_price = computed

        if offer.package_quantity == qty and offer.unit_price_unit == unit and offer.unit_price_rub == unit_price:
            enriched.append(offer)
        else:
            enriched.append(
                offer.model_copy(
                    update={
                        "package_quantity": qty,
                        "unit_price_unit": unit,
                        "unit_price_rub": unit_price,
                    }
                )
            )
    return enriched


# END_CONTRACT: enrich_offers_unit_price


# START_CONTRACT: rank_offers_by_unit_price
# PURPOSE: R-COMPARE-UNIT-PRICE.sort-by: rank eligible RUB offers by unit_price_rub within one compatible unit family.
# INPUTS: Priced everyday-RUB offers (already in_stock filtered) and optional preferred_unit from the query.
# OUTPUTS: (ranked_priced_offers, primary_unit_offers, target_unit, warnings).
# SIDE_EFFECTS: None.
def rank_offers_by_unit_price(
    priced: list[MarketOffer],
    *,
    preferred_unit: UnitName | None = None,
) -> tuple[list[MarketOffer], list[MarketOffer], UnitName | None, list[str]]:
    """Order priced offers by unit_price_rub within one unit family, warning on missing or mixed units."""
    with_unit = [
        offer for offer in priced if _valid_positive(offer.unit_price_rub) and offer.unit_price_unit in _VALID_UNITS
    ]
    without_unit = [
        offer
        for offer in priced
        if not (_valid_positive(offer.unit_price_rub) and offer.unit_price_unit in _VALID_UNITS)
    ]
    without_sorted = sorted(without_unit, key=lambda o: o.price_rub or 0.0)

    if not with_unit:
        if not priced:
            return [], [], None, []
        return (
            without_sorted,
            without_sorted,
            None,
            [
                "unit_price: none of the priced offers state an explicit weight, volume or pack count; "
                "falling back to everyday price ranking"
            ],
        )

    counts: Counter[UnitName] = Counter(
        o.unit_price_unit
        for o in with_unit
        if o.unit_price_unit in _VALID_UNITS  # type: ignore[misc]
    )
    if preferred_unit is not None and counts.get(preferred_unit, 0) > 0:
        target_unit: UnitName = preferred_unit
    else:
        target_unit = min(counts.keys(), key=lambda u: (-counts[u], UNIT_PRIORITY.index(u)))

    primary = sorted(
        (o for o in with_unit if o.unit_price_unit == target_unit),
        key=lambda o: (o.unit_price_rub or 0.0, o.price_rub or 0.0),
    )
    other_units = sorted(
        (o for o in with_unit if o.unit_price_unit != target_unit),
        key=lambda o: (str(o.unit_price_unit), o.unit_price_rub or 0.0, o.price_rub or 0.0),
    )

    warnings: list[str] = []
    if other_units:
        summary = ", ".join(f"{u}={counts[u]}" for u in UNIT_PRIORITY if counts[u] > 0)
        warnings.append(
            f"unit_price_mixed_units: offers span incompatible units ({summary}); "
            f"ranking by {target_unit} only — other units follow unranked"
        )
    if without_sorted:
        warnings.append(
            f"unit_price: {len(without_sorted)} priced offer(s) omit package quantity "
            "and are placed after unit-priced offers"
        )

    return primary + other_units + without_sorted, primary, target_unit, warnings


# END_CONTRACT: rank_offers_by_unit_price
# END_BLOCK_OFFER_ENRICHMENT_AND_RANKING
