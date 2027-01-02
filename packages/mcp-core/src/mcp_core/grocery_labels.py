"""Bound ordered grocery declarations before card rows become a public mapping."""

# START_MODULE_CONTRACT
# PURPOSE: Distinguish disputed rubric facts from positive declarations and incomplete trace-free claims.
# SCOPE: Pure, per-card projection; callers retain their native row, display and text limits.
# DEPENDS: stdlib re, typing; mcp_core.text_norm.
# LINKS: M-GROCERY-LABELS; M-TEXT-NORM; R-GROCERY-ADVISOR.evidence; R-GROCERY-ADVISOR.exclusions.
# KEYWORDS: clipped siblings, duplicate headings, ingredient veto, disputed variety.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# fold / label_name / label_fact: Give native parsers and the advisor one vocabulary for whole headings.
# readable_label / whole_declarations: Keep complete clauses without interpreting fragments as evidence.
# LabelMap: Retain bounded declaration slots and suppress disputed properties and unreliable negatives.
# END_MODULE_MAP

from __future__ import annotations

import re
from typing import Literal

from mcp_core.text_norm import normalize_text

# START_BLOCK_LABEL_VOCABULARY
Fact = Literal[
    "ingredients",
    "allergens",
    "possible_traces",
    "trace_free",
    "origin",
    "manufacturer",
    "packaging",
    "storage",
    "shelf_life",
    "grade",
    "harvest",
    "region",
    "acidity",
    "coffee_variety",
    "roast",
    "roast_date",
    "cheese_type",
    "milk_type",
    "aging",
    "starter",
    "processing",
]

_SPEC: dict[str, Fact] = {
    "состав": "ingredients",
    "полный состав": "ingredients",
    "ингредиенты": "ingredients",
    "ingredients": "ingredients",
    "allergens": "allergens",
    "может содержать в незначительных количествах": "possible_traces",
    "возможны следы": "possible_traces",
    "possible traces": "possible_traces",
    "аллергены": "allergens",
    "возможные следы": "possible_traces",
    "следы аллергенов": "possible_traces",
    "не содержит следов": "trace_free",
    "страна происхождения": "origin",
    "производитель": "manufacturer",
    "вид упаковки": "packaging",
    "упаковка": "packaging",
    "условия хранения": "storage",
    "срок годности": "shelf_life",
    "класс масла": "grade",
    "категория масла": "grade",
    "вид масла": "grade",
    "сорт масла": "grade",
    "классификация": "grade",
    "год урожая": "harvest",
    "дата сбора урожая": "harvest",
    "регион происхождения": "region",
    "кислотность": "acidity",
    "кислотность, %": "acidity",
    "сорт кофе": "coffee_variety",
    "степень обжарки": "roast",
    "дата обжарки": "roast_date",
    "вид сыра": "cheese_type",
    "тип молока": "milk_type",
    "срок созревания": "aging",
    "срок выдержки": "aging",
    "вид закваски": "starter",
    "тип обработки": "processing",
    "способ обработки": "processing",
    "способ термической обработки": "processing",
}
# Only a whole, unambiguous heading turns its value into positive evidence. Nothing
# depends on recognizing every possible wording: unknown fields withhold clearance.
_PRESENCE = re.compile(
    r"(?:содержит|(?:может|могут) (?:также )?содержать)(?: следы(?: аллергенов)?)?|"
    r"возможно (?:наличие|присутствие)(?: следов)?|"
    r"(?:contains|(?:may|might|can) (?:also )?contain)(?: traces of)?"
)
POSITIVE_WARNINGS = frozenset({"allergens", "possible_traces"})
FEATURE_ITEM_CHARS = 80
SHORT_FACT_LIMIT = 180
INGREDIENT_LIMIT = 800
COMPOSITION_LIMIT = 1000


def fold(text: str) -> str:
    return " ".join(normalize_text(text).casefold().replace("ё", "е").split())


def label_name(heading: str) -> str:
    return fold(heading).removesuffix(":").rstrip()


def label_fact(name: str) -> Fact | None:
    """Classify a normalized, whole heading, never a substring of seller prose."""
    return "possible_traces" if _PRESENCE.fullmatch(name) else _SPEC.get(name)


# END_BLOCK_LABEL_VOCABULARY


# START_BLOCK_CARD_PROJECTION
def readable_label(text: str, ceiling: int) -> str | None:
    """Use the same clipping and legibility checks before joining and before scoring."""
    if len(text) >= ceiling or "..." in text or "…" in text:
        return None
    value = fold(text)
    return value if value.isprintable() and any(c.isalnum() for c in value) else None


def whole_declarations(values: list[str], separator: str, ceiling: int) -> str:
    # The advisor rejects a value *at* the clipping boundary. A long sibling must not
    # make an independently readable warning disappear, in either native order.
    result = ""
    for value in values:
        if readable_label(value, ceiling) is None:
            continue
        candidate = result + separator + value if result else value
        if len(candidate) < ceiling:
            result = candidate
    # Keep the native display when there is no usable clause. It remains ineligible.
    return result or values[0]


class LabelMap:
    """One slot per normalized heading, including a withdrawn product claim."""

    def __init__(self, limit: int, *, display_items: int | None = None, retain_unknown: bool = False) -> None:
        self.incomplete = False
        self._limit = limit
        self._display_items = display_items
        self._retain_unknown = retain_unknown
        self._rows: dict[str, tuple[str, list[str]]] = {}

    def add(self, heading: str, raw: object, *, limit: int | None = None) -> None:
        # Flattening a list/object would silently select a single component.
        if not isinstance(raw, str) or not (text := raw.strip()):
            self.incomplete = True
            return
        if limit is not None and len(text) > limit:
            self.incomplete = True
            text = text[:limit]
        self.add_values(heading, [text])

    # START_CONTRACT: add_values
    # PURPOSE: Never choose a side of a dispute or turn lost evidence into a negative claim.
    # INPUTS: Native title and the bounded, nonempty display values of a single row.
    # OUTPUTS: None.
    # SIDE_EFFECTS: Updates only this card's slots and loss flag.
    # END_CONTRACT: add_values
    def add_values(self, heading: str, values: list[str]) -> None:
        name = label_name(heading)
        if not name or not values:
            self.incomplete = True
            return
        if name not in self._rows:
            if len(self._rows) >= self._limit:
                self.incomplete = True
                return
        else:
            heading, previous = self._rows[name]
            if previous == values:
                return
            self.incomplete = True
            fact = label_fact(name)
            if fact not in POSITIVE_WARNINGS and fact != "ingredients" and not (fact is None and self._retain_unknown):
                # Keep the empty slot: neither another row nor a spelling variant can revive it.
                values = []
            elif self._display_items is not None:
                values = [v[:FEATURE_ITEM_CHARS] for v in (previous + values)[: self._display_items]]
            elif fact is None:
                # Preserve unfamiliar Magnit statements for display only; they earn no rubric credit.
                values = ["; ".join(previous + values)[:COMPOSITION_LIMIT]]
            else:
                ceiling = INGREDIENT_LIMIT if fact == "ingredients" else SHORT_FACT_LIMIT
                values = [whole_declarations(previous + values, "; ", ceiling)]
        self._rows[name] = heading, values

    def merge_direct(self, heading: str, text: str) -> str:
        """Reconcile a separate scalar field only when the table also supplied that heading."""
        name = label_name(heading)
        if not text or name not in self._rows:
            return text
        self.add(heading, text)
        return ", ".join(self._rows[name][1])

    def project(self) -> dict[str, str]:
        result = {}
        for name, (heading, values) in self._rows.items():
            if not values:
                continue
            text = ", ".join(values)
            fact = label_fact(name)
            if self._display_items is not None and (fact in POSITIVE_WARNINGS or fact == "ingredients"):
                whole = whole_declarations(values, ", ", FEATURE_ITEM_CHARS)
                if whole != text:
                    self.incomplete = True
                    text = whole
            result[heading] = text
        # The advisor can receive just the card, without the separate parser notices.
        if self.incomplete:
            result = {k: v for k, v in result.items() if label_fact(label_name(k)) != "trace_free"}
        return result


# END_BLOCK_CARD_PROJECTION
