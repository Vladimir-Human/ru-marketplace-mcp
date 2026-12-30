"""Pure, opt-in grocery checkout estimates. A shelf rate is not a sale increment.

START_MODULE_CONTRACT
PURPOSE: Validate a shopping plan and quote one compatible SKU in whole sale units before ranking.
SCOPE: Explicit quantities, label constraints, weighed steps and isolated online quantity tiers.
        No I/O, currency conversion, inferred stock, promotion stacking or changes to sticker prices.
DEPENDS: compare_connector.models_output, unit_price; Pydantic; decimal, math, re.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.lines; R-NO-FABRICATION; R-COMPARE-CONDITIONAL-PRICE.
END_MODULE_CONTRACT
START_MODULE_MAP
  BasketPlan / BasketLine: Strict CLI-only input; not an alternative spelling of MCP string queries.
  Purchase: A traceable amount, sale increment count, surplus and line cost.
  _preferences: Require positive label evidence; return the names of unmet soft preferences.
  quote_line: Round quantities up, check known stock, then round money once per line.
END_MODULE_MAP
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Annotated, Literal, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from compare_connector.models_output import MarketOffer
from compare_connector.unit_price import extract_quantity

Unit = Literal["package", "pcs", "kg", "g", "l", "ml"]
Attribute = Literal["brand", "fat", "category", "type"]
Label = Annotated[str, Field(min_length=1, max_length=80)]
_PERCENT = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d+)?)\s*%")
_GRADE = re.compile(r"(?<!\w)[сc]([0123ов])(?!\w)", re.IGNORECASE)
_SCALE = {"g": ("kg", 1000), "ml": ("l", 1000)}
_CENT = Decimal("0.01")


# START_BLOCK_PLAN
class BasketLine(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    query: str = Field(min_length=2, max_length=200)
    quantity: float = Field(ge=0.000001, le=1_000_000, allow_inf_nan=False)
    unit: Unit
    preferred_package_size: Label | None = None
    preferred_brands: list[Label] = Field(
        default_factory=list, max_length=20, validation_alias=AliasChoices("preferred_brands", "preferred_brand")
    )
    excluded_brands: list[Label] = Field(default_factory=list, max_length=20)
    required_attributes: dict[Attribute, Label] = Field(default_factory=dict)
    preferred_attributes: dict[Attribute, Label] = Field(default_factory=dict)
    allow_substitutes: bool = True

    @field_validator("preferred_brands", mode="before")
    @classmethod
    def _preferred(cls, value: object) -> object:
        if value is None:
            return []
        return [value] if isinstance(value, str) else value

    @model_validator(mode="after")
    def _valid_line(self) -> Self:
        if self.unit in ("pcs", "package") and not self.quantity.is_integer():
            raise ValueError("pcs and package require whole numbers")
        size = self.preferred_package_size
        if size is not None and (
            not re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?\s*[a-zа-я]+", size, re.IGNORECASE)
            or extract_quantity(size) is None
        ):
            raise ValueError("expected one explicit pack size, e.g. 250 g")
        for attributes in (self.required_attributes, self.preferred_attributes):
            if "fat" in attributes and not _PERCENT.fullmatch(attributes["fat"]):
                raise ValueError("fat must be a percentage")
            if "category" in attributes and not _GRADE.fullmatch(attributes["category"]):
                raise ValueError("expected an egg grade, e.g. С1")
        return self


class BasketPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[BasketLine] = Field(min_length=2, max_length=15)
    use_online_tiers: bool = False


class Purchase(BaseModel):
    """Amounts stay in the requested unit; show the pack count or number of sale steps separately."""

    requested_quantity: float
    unit: Unit
    sale_units: int
    basis: Literal["pack", "weight_step", "weighed_pack"]
    purchased_quantity: float
    surplus: float
    regular_total_rub: float
    line_total_rub: float
    applied_min_qty: int | None
    estimated: bool
    substitutions: list[str]


# END_BLOCK_PLAN


# START_BLOCK_ELIGIBILITY
def _fold(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def _matches(key: Attribute, value: str, title: str, brand: str) -> bool:
    value = _fold(value)
    if key == "brand":
        return brand == value
    if key == "fat":
        if re.search(r"\d\s*[-–—]\s*\d", title):
            return False
        stated = {Decimal(n.replace(",", ".")) for n in _PERCENT.findall(title)}
        return stated == {Decimal(value.rstrip("% ").replace(",", "."))}
    if key == "category":
        return set(_GRADE.findall(title)) == {value[1]}
    # A literal label only, never a nutrition, allergy or ingredient inference.
    phrase = rf"(?<!\w){re.escape(value)}(?!\w)"
    return bool(re.search(phrase, title)) and not re.search(rf"(?:не|без|not)\s+{phrase}", title)


def _preferences(line: BasketLine, offer: MarketOffer, size: tuple[str, Decimal] | None) -> list[str] | None:
    title, brand = _fold(offer.title), _fold(offer.brand)
    # The general model matcher can abstain on Russian words. Do not buy an unrelated search result.
    words = re.findall(r"\w+", _fold(line.query))
    if not words or not set(words).issubset(re.findall(r"\w+", f"{title} {brand}")):
        return None
    if line.excluded_brands and (not brand or brand in map(_fold, line.excluded_brands)):
        return None
    if any(not _matches(k, v, title, brand) for k, v in line.required_attributes.items()):
        return None
    missed: list[str] = [k for k, v in line.preferred_attributes.items() if not _matches(k, v, title, brand)]
    if line.preferred_brands and brand not in map(_fold, line.preferred_brands):
        missed.append("brand")
    if line.preferred_package_size:
        want = extract_quantity(line.preferred_package_size)
        if want is None or size != (want.unit, _measure(want.quantity)):
            missed.append("package_size")
    return missed if line.allow_substitutes or not missed else None


# END_BLOCK_ELIGIBILITY


# START_BLOCK_CHECKOUT
def _measure(value: float) -> Decimal:
    # Remove float noise introduced when converting grams/ml in the shared quantity parser.
    return Decimal(format(value, ".12g"))


def _size(offer: MarketOffer) -> tuple[str, Decimal] | None:
    terms = offer.sale_terms
    if terms.basis != "pack":
        kg = terms.step_kg
        return ("kg", _measure(kg)) if kg and math.isfinite(kg) and kg > 0 else None
    size = None
    if offer.package_quantity and offer.unit_price_unit:
        size = (offer.unit_price_unit, _measure(offer.package_quantity))
    for unit, value in (("kg", terms.weight_g), ("l", terms.volume_ml)):
        if value is not None and math.isfinite(value) and value > 0:
            native = (unit, _measure(value) / 1000)
            if size is not None and size != native:
                return None  # Never choose a side of conflicting measurements or equate kg to litres.
            size = native
    return size


def _online_rate(offer: MarketOffer, count: int, regular: Decimal) -> tuple[Decimal, int | None]:
    terms = offer.sale_terms
    if (
        terms.basis != "pack"
        or not offer.product_id
        or not offer.store_key
        or offer.in_stock is not True
        or terms.available is None
    ):
        return regular, None
    rates: dict[int, Decimal] = {}
    for minimum, price in terms.online_tiers:
        if not (2 <= minimum <= count and float(minimum).is_integer() and price > 0 and math.isfinite(price)):
            continue
        rate = Decimal(str(price))
        if rates.setdefault(int(minimum), rate) != rate:
            return regular, None  # conflicting rates at the same threshold
    if rates:
        threshold = max(rates)
        if rates[threshold] < regular:
            return rates[threshold], threshold
    return regular, None


def quote_line(line: BasketLine, offer: MarketOffer, *, use_online_tiers: bool) -> Purchase | None:
    """Quote one already comparable everyday offer. A rate without a known increment is not purchasable."""
    if offer.in_stock is False or offer.price_rub is None or not 0 < offer.price_rub <= 1e12:
        return None
    terms = offer.sale_terms
    size = _size(offer)
    if terms.basis != "pack" and size is None:
        return None
    if terms.basis == "pack" and re.search(
        r"(?:за\s+|/)\s*(?:1\s*)?(?:кг|kg|л|100\s*г)\b|[~≈]\s*\d", _fold(offer.title)
    ):
        return None
    missed = _preferences(line, offer, size)
    if missed is None:
        return None

    requested = Decimal(str(line.quantity))
    if line.unit == "package":
        if terms.basis == "weight_step":
            return None
        step = Decimal(1)
    else:
        unit, scale = _SCALE.get(line.unit, (line.unit, 1))
        if size is None or size[0] != unit:
            return None
        step = size[1] * scale
        if line.unit == "pcs" and step != step.to_integral_value():
            return None
    if not Decimal("0.000001") <= step <= 1_000_000:
        return None
    count = int((requested / step).to_integral_value(rounding=ROUND_CEILING))
    bought = count * step
    stock_units = Decimal(count) if terms.basis == "pack" else count * _measure(terms.step_kg or 0)
    if terms.available is not None and (not math.isfinite(terms.available) or stock_units > _measure(terms.available)):
        return None

    regular = Decimal(str(offer.price_rub))
    rate, threshold = _online_rate(offer, count, regular) if use_online_tiers else (regular, None)
    multiplier = stock_units if terms.basis == "weight_step" else Decimal(count)
    total = (rate * multiplier).quantize(_CENT, rounding=ROUND_HALF_UP)
    if total <= 0:
        return None
    return Purchase(
        requested_quantity=line.quantity,
        unit=line.unit,
        basis=terms.basis,
        sale_units=count,
        purchased_quantity=float(bought),
        surplus=float(bought - requested),
        regular_total_rub=float((regular * multiplier).quantize(_CENT, rounding=ROUND_HALF_UP)),
        line_total_rub=float(total),
        applied_min_qty=threshold,
        estimated=terms.basis != "pack",
        substitutions=missed,
    )


# END_BLOCK_CHECKOUT
