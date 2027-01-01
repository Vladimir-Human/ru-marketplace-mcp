"""Exercise Magnit label conflicts through the native parser and grocery advisor (#397)."""

# START_MODULE_CONTRACT
# PURPOSE: Never turn incomplete declarations into exclusion clearance or alternative picks.
# SCOPE: Offline, controlled label mutations on a captured Magnit card.
# KEYWORDS: whole composition, clipped sibling, peanut warning.
# DEPENDS: pytest; mcp_core registry; Magnit card parser/model; compare_connector grocery advisor.
# LINKS: M-MAGNIT-PARSER; M-GROCERY-ADVISOR; R-GROCERY-ADVISOR.exclusions; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _oil: Use the native card serialization boundary before collecting evidence.
# Conflict tests: Check explicit vetoes, missing evidence, all picks and alternatives.
# Composition duplicates: Preserve explicit risks in either order beside unreadable declarations.
# END_MODULE_MAP

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path

import pytest
from compare_connector.advisor_models import AdvisorRequest, ProductEvidence
from compare_connector.grocery_advisor import card_evidence, evaluate_products
from compare_connector.models_output import MarketOffer
from mcp_core.sources import BY_NAME


# START_BLOCK_MAGNIT
def _oil(pid: str, labels: list[tuple[str, object]], rows: list[tuple[str, object]]) -> ProductEvidence:
    source = BY_NAME["magnit"]
    native = import_module(source.module)
    fixture = Path(__file__).resolve().parents[2] / source.package / "tests" / "fixtures" / "card_coffee_regular.json"
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    composition, _, table, *_ = raw["details"]
    raw.update(id=pid, name="Масло оливковое 500 мл")
    raw["details"] = [{**composition, "name": name, "value": value} for name, value in labels]
    table["parameters"] = [{"name": key, "value": value} for key, value in rows]
    raw["details"].append(table)
    parsed, _ = native.parser.parse_card(raw, product_id=pid, store_code="992301")
    card = native.MagnitCardResponse(**parsed)
    offer = MarketOffer(source="magnit", product_id=pid, title=card.title, store_key=card.store_code)
    return card_evidence(offer, card.model_dump(mode="json", by_alias=False))


_SAFE = [("Состав", "оливки")]
_SPECS = [("Не содержит следов", "арахис"), ("Класс масла", "Virgin")]


@pytest.mark.req("R-GROCERY-ADVISOR.exclusions", "R-GROCERY-ADVISOR.ranking", "R-OFFLINE")
@pytest.mark.parametrize(
    ("labels", "rows", "expected"),
    [
        ([*_SAFE, ("Состав", "оливки, арахис")], _SPECS, "excluded"),
        ([*_SAFE, ("СОСТАВ:", "оливки, арахис")], _SPECS, "excluded"),
        ([*_SAFE, ("Состав", "оливки, соль")], _SPECS, "unknown"),
        ([*_SAFE, ("Состав", "оливки, " * 150 + "арахис")], _SPECS, "unknown"),
        ([*_SAFE, ("Аллергены", "арахис")], _SPECS, "excluded"),
        ([], [*_SPECS, ("Состав", "арахис"), ("Состав", "оливки")], "excluded"),
        (_SAFE, [*_SPECS, ("Может содержать", "арахис"), ("Может содержать", "соя")], "excluded"),
        (_SAFE, [("Не содержит следов", "соя"), *_SPECS], "unknown"),
        (_SAFE, [*_SPECS, ("Аллергены", None)], "unknown"),
        (_SAFE, [*_SPECS, ("Аллергены", ["соя", "арахис"])], "unknown"),
        (_SAFE, _SPECS + [(f"Поле {i}", "значение") for i in range(23)] + [("Аллергены", "арахис")], "unknown"),
    ],
    ids=[
        "composition",
        "heading",
        "disagreement",
        "length",
        "block",
        "table",
        "traces",
        "negative",
        "empty",
        "list",
        "cap",
    ],
)
def test_conflict_cannot_become_a_pick_or_alternative(labels, rows, expected) -> None:
    request = AdvisorRequest(query="оливковое масло", exclude_ingredients=["арахис"])
    bad = _oil("8000008410", labels, rows)
    result = evaluate_products(request, [bad])
    [row] = result.products
    assert (row.restriction.status, row.decision) == (expected, "avoid" if expected == "excluded" else "unknown")
    assert row.compare_query is None and result.best_quality is result.best_budget is result.best_value is None
    control = _oil("8000008411", _SAFE * 2, _SPECS * 2)
    combined = evaluate_products(request, [bad, control])
    accepted, rejected = combined.products
    assert accepted.product_id == control.product_id and accepted.restriction.status == "no_match"
    assert combined.best_quality == combined.best_budget == accepted.ref
    assert not accepted.alternatives and rejected.alternatives == [accepted.ref]


@pytest.mark.req("R-GROCERY-ADVISOR.exclusions", "R-OFFLINE")
@pytest.mark.parametrize("reverse", [False, True])
def test_readable_composition_survives_clipped_duplicate(reverse: bool) -> None:
    labels = [("Состав", "оливки, арахис"), ("Состав", "а" * 1001)]
    if reverse:
        labels.reverse()
    product = _oil("8000008410", labels, _SPECS)
    request = AdvisorRequest(query="оливковое масло", exclude_ingredients=["арахис"])
    [row] = evaluate_products(request, [product]).products
    assert (row.decision, row.restriction.matched) == ("avoid", ["арахис"])
    assert "trace_free" not in row.facts and row.compare_query is None


@pytest.mark.req("R-GROCERY-ADVISOR.exclusions", "R-OFFLINE")
@pytest.mark.parametrize("reverse", [False, True])
def test_standalone_and_table_composition_share_the_same_veto(reverse: bool) -> None:
    readable = ("Состав", "оливки, арахис")
    clipped = ("СОСТАВ:", "а" * 1001)
    block, table = (clipped, readable) if reverse else (readable, clipped)
    product = _oil("8000008410", [block], [*_SPECS, table])
    request = AdvisorRequest(query="оливковое масло", exclude_ingredients=["арахис"])
    [row] = evaluate_products(request, [product]).products
    assert (row.decision, row.restriction.matched) == ("avoid", ["арахис"])
    assert "trace_free" not in row.facts and row.compare_query is None


# END_BLOCK_MAGNIT
