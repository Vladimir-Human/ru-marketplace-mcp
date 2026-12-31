"""Preserve disagreeing Magnit label values within the public card limits."""

# START_MODULE_CONTRACT
# PURPOSE: Detect first/last-wins and partial negative declarations in native card parsing.
# SCOPE: Perturb only label fields on a pinned offline card.
# DEPENDS: pytest; magnit_connector.parser.
# LINKS: M-MAGNIT-PARSER; R-MAGNIT-CONNECTOR; R-GROCERY-ADVISOR.exclusions; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _card: Replay a captured card with controlled duplicate declarations.
# Label tests: Keep positive evidence, withhold ambiguous negatives and respect display caps.
# END_MODULE_MAP

from __future__ import annotations

import json
from pathlib import Path

import pytest
from magnit_connector import parser


# START_BLOCK_LABELS
def _card(
    compositions: list[str], rows: list[tuple[str, object]], *, blocks: tuple[tuple[str, object], ...] = ()
) -> tuple[dict, list[str]]:
    fixture = Path(__file__).parent / "fixtures" / "card_coffee_regular.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    composition, _, table, *_ = payload["details"]
    table["parameters"] = [{"name": name, "value": value} for name, value in rows]
    payload["details"] = [*({**composition, "value": value} for value in compositions), table]
    payload["details"].extend({**composition, "name": name, "value": value} for name, value in blocks)
    return parser.parse_card(payload, product_id="8000008410", store_code="992301")


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
def test_disagreeing_compositions_keep_both_risks_without_duplicate_noise() -> None:
    rows = [("Не содержит следов", "арахис")]
    identical, warnings = _card(["оливки", "оливки"], rows * 2)
    assert identical["composition"] == "оливки" and identical["characteristics"] == dict(rows) and not warnings
    card, warnings = _card(["оливки, соя", "оливки, арахис"], rows)
    assert "соя" in card["composition"] and "арахис" in card["composition"]
    assert "Не содержит следов" not in card["characteristics"] and warnings


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
@pytest.mark.parametrize("name", ["Состав", "Аллергены", "Может содержать"])
def test_repeated_table_label_does_not_overwrite_a_risk(name: str) -> None:
    rows = [(name, "арахис"), (name, "соя"), ("Не содержит следов", "арахис")]
    card, warnings = _card([], rows)
    assert {"арахис", "соя"} <= set(card["characteristics"][name].replace(";", " ").split())
    assert "Не содержит следов" not in card["characteristics"] and warnings


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
def test_clipped_declarations_never_leave_an_unqualified_negative() -> None:
    rows = [("НЕ СОДЕРЖИТ СЛЕДОВ:", "арахис")]
    long, warnings = _card(["оливки, " * 150 + "арахис"], rows)
    assert len(long["composition"]) <= 1000 and "НЕ СОДЕРЖИТ СЛЕДОВ:" not in long["characteristics"]
    assert warnings
    rows.extend((f"Поле {i}", "значение") for i in range(24))
    full, warnings = _card(["оливки"], [*rows, ("Возможны следы", "арахис")])
    assert len(full["characteristics"]) <= 25 and "НЕ СОДЕРЖИТ СЛЕДОВ:" not in full["characteristics"]
    assert warnings


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
@pytest.mark.parametrize("heading", ["Может также содержать", "Содержит", "Возможно присутствие", "Особая маркировка"])
@pytest.mark.parametrize("standalone", [False, True], ids=["table", "block"])
def test_standalone_and_repeated_warnings_survive_without_losing_other_fields(heading: str, standalone: bool) -> None:
    rows = [("Бренд", "Monarch"), ("Вес, кг", "0.2"), ("Не содержит следов", "арахис")]
    risk = (heading, "арахис")
    if standalone:
        card, _ = _card(["кофе"], rows, blocks=(risk,))
        assert card["characteristics"][heading] == "арахис"
    else:
        card, warnings = _card(["кофе"], [*rows, risk, (heading, "соя")])
        assert card["characteristics"][heading] == "арахис; соя"
        assert "Не содержит следов" not in card["characteristics"]
        assert any(w.startswith("info:incomplete_labels:") for w in warnings)
    assert card["brand"] == "Monarch" and card["weight_g"] == 200 and card["composition"] == "кофе"


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
@pytest.mark.parametrize("loss", ["empty", "non-string", "over-cap", "block", "over-length"])
def test_unreadable_warning_withholds_only_the_negative(loss: str) -> None:
    negative = "НЕ СОДЕРЖИТ СЛЕДОВ:"
    rows: list[tuple[str, object]] = [(negative, "арахис"), ("Сорт кофе", "Арабика")]
    control, warnings = _card(["кофе"], rows)
    assert control["characteristics"] == dict(rows) and not warnings
    heading = "Может также содержать"
    if loss == "block":
        card, warnings = _card(["кофе"], rows, blocks=((heading, None),))
    elif loss == "over-length":
        card, warnings = _card(["кофе"], [*rows, (heading, "соя, " * 201 + "арахис")])
        assert len(card["characteristics"][heading]) <= 1000
    else:
        if loss == "over-cap":
            rows.extend((f"Поле {i}", "значение") for i in range(23))
        value = {"empty": "", "non-string": ["соя", "арахис"], "over-cap": "арахис"}[loss]
        card, warnings = _card(["кофе"], [*rows, (heading, value)])
    assert negative not in card["characteristics"] and len(card["characteristics"]) <= 25
    assert card["characteristics"]["Сорт кофе"] == "Арабика" and card["composition"] == "кофе"
    assert any(w.startswith("info:incomplete_labels:") for w in warnings)


@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-GROCERY-ADVISOR.exclusions")
def test_empty_table_warning_cannot_be_mistaken_for_a_neutral_container() -> None:
    fixture = Path(__file__).parent / "fixtures" / "card_coffee_regular.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    table = payload["details"][2]
    table["parameters"].append({"name": "Не содержит следов", "value": "арахис"})
    control, notices = parser.parse_card(payload, product_id="8000008410", store_code="992301")
    assert control["characteristics"]["Не содержит следов"] == "арахис" and not notices
    payload["details"].append({**table, "name": "Может также содержать", "parameters": []})
    card, notices = parser.parse_card(payload, product_id="8000008410", store_code="992301")
    assert "Не содержит следов" not in card["characteristics"] and notices
    assert card["brand"] == control["brand"] and card["composition"] == control["composition"]


# END_BLOCK_LABELS
