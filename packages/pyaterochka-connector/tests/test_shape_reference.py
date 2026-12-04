"""Reference shape signatures for Pyaterochka (5ka.ru), pinned to real captured fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp_core.resilience import shape_signature
from pyaterochka_connector import parser, shape_reference

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
def test_search_fixture_matches_required_keys_and_output_shape() -> None:
    raw = _load("search_milk.json")
    raw_sig = shape_signature(raw)
    assert shape_reference.missing_required_paths(raw_sig, shape_reference.SEARCH_REQUIRED_KEYS) == []

    items = parser.parse_search_products(raw)
    out_sig = shape_signature({"items": [it.model_dump() for it in items]})
    assert tuple(out_sig) == shape_reference.SEARCH_OUTPUT_SHAPE


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
def test_card_fixture_matches_required_keys_and_output_shape() -> None:
    raw = _load("card_milk.json")
    raw_sig = shape_signature(raw)
    assert shape_reference.missing_required_paths(raw_sig, shape_reference.CARD_REQUIRED_KEYS) == []

    card, _warnings = parser.parse_card_product(
        raw, requested_id="4333821", canonical_url="https://5ka.ru/product/--4333821/", tier="cdp"
    )
    out_sig = shape_signature(card.model_dump(exclude={"meta"}))
    assert tuple(out_sig) == shape_reference.CARD_OUTPUT_SHAPE
