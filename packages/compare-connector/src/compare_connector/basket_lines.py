"""Pure, opt-in grocery checkout estimates. A shelf rate is not a sale increment.

START_MODULE_CONTRACT
PURPOSE: Validate a shopping plan and quote one compatible SKU in whole sale units before ranking.
SCOPE: Explicit quantities, label constraints, weighed steps and isolated online quantity tiers.
        No I/O, currency conversion, inferred stock, promotion stacking or changes to sticker prices.
DEPENDS: compare_connector.grocery_pricing, models_output, unit_price; Pydantic; decimal, math, re.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.lines; R-NO-FABRICATION; R-COMPARE-CONDITIONAL-PRICE.
KEYWORDS: reported limit, insufficient stock, unmatched item, fixed pack.
END_MODULE_CONTRACT
START_MODULE_MAP
  BasketPlan / BasketLine: Strict quantity input beside unchanged single-offer string baskets.
  Purchase: A traceable amount, sale increment count, surplus and line cost.
  StockUse: Book the same SKU cumulatively within a single proposed checkout, never across alternatives.
  _matches: Require the requested label itself, not an ingredient, negation or bound.
  _preferences: Require positive label evidence; return the names of unmet soft preferences.
  assess_line: Round quantities up, retain a known pack shortage or round money once per purchasable line.
  quote_line: Return only purchasable amounts for other planners.
END_MODULE_MAP
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Annotated, Literal, NamedTuple, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from compare_connector.grocery_pricing import _available
from compare_connector.models_output import MarketOffer
from compare_connector.unit_price import extract_quantity, uncertain_pack_size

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


BasketItems = (
    Annotated[list[str], Field(min_length=2, max_length=15)]
    | Annotated[list[BasketLine], Field(min_length=2, max_length=15)]
)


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
    available_sale_units: int | None
    applied_min_qty: int | None
    estimated: bool
    substitutions: list[str]


class StockUse:
    """An allocation local to one scenario. Never debit a single-store trial from the split plan."""

    def __init__(self) -> None:
        self._used: dict[tuple[str, str, str, str], tuple[int, int | None]] = {}
        self.conflict = False

    def reserve(self, offer: MarketOffer, cost: Purchase | None) -> bool:
        if not offer.product_id:
            return True
        key = (offer.source, offer.store_key, offer.product_id, offer.variant_id)
        used, old_limit = self._used.get(key, (0, None))
        units = cost.sale_units if cost else 1  # One checked listing per string query.
        limit = cost.available_sale_units if cost else None
        if limit is None:
            limit = _available(offer, include_listing_limit=True)
        if old_limit is not None and (limit is None or old_limit < limit):
            limit = old_limit
        if limit is not None and used + units > limit:
            self.conflict = True
            return False
        self._used[key] = (used + units, limit)
        return True


# END_BLOCK_PLAN


# START_BLOCK_ELIGIBILITY
def _fold(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def _matches(key: Attribute, value: str, title: str, brand: str) -> bool:
    value = _fold(value)
    if key == "brand":
        return brand == value
    if key == "fat":
        # A declared bound, range endpoint or negated value is not a fat percentage.
        stated = set()
        for match in _PERCENT.finditer(title):
            before, after = title[: match.start()], title[match.end() :]
            if re.search(
                r"(?:\b(?:не|без|от|до|менее|более|меньше|больше)|[<>≤≥≈~]|\d\s*%?\s*(?:[-–—…]|\.{2,}))\s*$", before
            ):
                return False
            if re.match(r"\s*(?:(?:[-–—…]|\.{2,})\s*\d|и\s+(?:ниже|выше|более|менее|меньше|больше)\b)", after):
                return False
            stated.add(Decimal(match[1].replace(",", ".")))
        return stated == {Decimal(value.rstrip("% ").replace(",", "."))}
    if key == "category":
        return set(_GRADE.findall(title)) == {value[1]} and not re.search(r"\b(?:не|без|not)\s+[сc][0123ов]\b", title)
    # A type named only as an ingredient does not describe the product itself.
    phrase = rf"(?<!\w){re.escape(value)}(?!\w)"
    primary = re.split(r"\b(?:смесь|с добавлением|содержит|в составе|blend of|with added)\b", title, maxsplit=1)[0]
    return bool(re.search(phrase, primary)) and not re.search(rf"\b(?:не|без|not)\s+{phrase}", title)


def _preferences(line: BasketLine, offer: MarketOffer, size: tuple[str, Decimal] | None) -> list[str] | None:
    title, brand = _fold(offer.title), _fold(offer.brand)
    # The general model matcher can abstain on Russian words. Do not buy an unrelated search result.
    words = re.findall(r"\w+", _fold(line.query))
    if not words or not set(words).issubset(re.findall(r"\w+", f"{title} {brand}")):
        return None
    # A product category in the title is stronger evidence than a flavour or an ingredient named later.
    category = set(re.findall(r"\w+", _fold(offer.sale_terms.category)))
    named_categories = category.intersection(re.findall(r"\w+", title))
    if named_categories and named_categories.isdisjoint(words):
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
        if offer.sale_terms.basis != "pack" or want is None or size != (want.unit, _measure(want.quantity)):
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


class PackShortage(NamedTuple):
    """A rejected offer, never a purchase or a claim about other candidates."""

    offer: MarketOffer
    needed: int
    available: int


def quote_line(line: BasketLine, offer: MarketOffer, *, use_online_tiers: bool) -> Purchase | None:
    """Checkout and watch callers only need feasible quotes."""
    result = assess_line(line, offer, use_online_tiers=use_online_tiers)
    return result if isinstance(result, Purchase) else None


def assess_line(line: BasketLine, offer: MarketOffer, *, use_online_tiers: bool) -> Purchase | PackShortage | None:
    """Quote one already comparable everyday offer. A rate without a known increment is not purchasable."""
    if offer.in_stock is False or offer.price_rub is None or not 0 < offer.price_rub <= 1e12:
        return None
    terms = offer.sale_terms
    size = _size(offer)
    if terms.basis != "pack" and size is None:
        return None
    if terms.basis == "pack" and (
        uncertain_pack_size(offer.title)
        or re.search(r"(?:за\s+|/)\s*(?:1\s*)?(?:кг|kg|л|100\s*г)\b", _fold(offer.title))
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
    available = None
    if terms.available is not None:
        stock_step = terms.stock_step
        if not (math.isfinite(terms.available) and stock_step and math.isfinite(stock_step) and stock_step > 0):
            return None
        available = int(_measure(terms.available) / _measure(stock_step))
        if count > available:
            # Do not publish a rounded fraction, a boolean or a contradictory stock count as a pack limit.
            if (
                terms.basis == "pack"
                and not terms.ambiguous_pack
                and not isinstance(terms.available, bool)
                and not isinstance(stock_step, bool)
                and available > 0
                and terms.available == available * stock_step
            ):
                return PackShortage(offer, count, available)
            return None
    elif terms.listing_limit is not None:
        ceiling = _available(offer, include_listing_limit=True)
        if ceiling is None or count > ceiling:
            return None  # Leave the confirmed count unknown for strict stock and tier checks.

    regular = Decimal(str(offer.price_rub))
    rate, threshold = _online_rate(offer, count, regular) if use_online_tiers else (regular, None)
    multiplier = count * _measure(terms.step_kg or 0) if terms.basis == "weight_step" else Decimal(count)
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
        available_sale_units=available,
        applied_min_qty=threshold,
        estimated=terms.basis != "pack",
        substitutions=missed,
    )


# END_BLOCK_CHECKOUT
