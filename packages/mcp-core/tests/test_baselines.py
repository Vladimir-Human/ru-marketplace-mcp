"""Regression tests for the value-free detector, independent of any canary transport."""
# START_MODULE_CONTRACT
# PURPOSE: Prove structural drift and tolerance on captured grocery and WB response shapes.
# SCOPE: Pure comparisons and scoped observation, no upstream fetches or generated markup.
# DEPENDS: pytest; mcp_core.baselines,resilience,structural; stdlib asyncio,json,pathlib.
# LINKS: M-BASELINES; M-STRUCTURAL; R-GOLDEN-BASELINES.compare; R-GOLDEN-BASELINES.selfcheck.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Exercise disappearing/retyped fields, nesting, widgets, dynamic data and isolation.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp_core import resilience as R


def _listing() -> dict:
    path = Path(__file__).resolve().parents[2] / "wb-connector/tests/fixtures/search_v9_live.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
@pytest.mark.parametrize("mutation", ["remove", "rename", "move", "retype", "boolean", "mixed"])
def test_captured_stock_loss_reports_path_and_impact(mutation: str) -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    payload = _listing()
    expected = fingerprint(payload)
    for index, row in enumerate(payload["products"]):
        qty = row.pop("totalQuantity")
        if mutation == "rename":
            row["quantity"] = qty
        elif mutation == "move":
            row["stock"] = {"totalQuantity": qty}
        elif mutation == "retype":
            row["totalQuantity"] = str(qty)
        elif mutation == "boolean":
            row["totalQuantity"] = True
        elif mutation == "mixed":
            row["totalQuantity"] = str(qty) if index == 0 else qty
    problems = compare_shapes(expected, fingerprint(payload))
    assert any("products[].totalQuantity" in issue and "stock" in issue for issue in problems)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_real_catalogue_and_price_nesting_are_required() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    payload = _listing()
    expected = fingerprint(payload)
    assert "products[].sizes[].price.product" in expected
    for row in payload["products"]:
        for size in row["sizes"]:
            size["product"] = size.pop("price")["product"]
    assert any("sizes[].price" in p for p in compare_shapes(expected, fingerprint(payload)))
    assert compare_shapes(expected, fingerprint({"products": []}))
    assert compare_shapes(expected, fingerprint({"products[].id": 1}))


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_dynamic_values_page_length_unknown_keys_and_optional_fields_are_ignored() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    payload = _listing()
    expected = fingerprint(payload)
    payload["products"] = payload["products"][:1]
    row = payload["products"][0]
    row["id"] += 10
    row["name"] = "unpublished product title"
    row["totalQuantity"] = 0
    row["sizes"][0]["price"]["product"] = 1.25
    row["unpublished_extra_key"] = {"title": "unpublished value"}
    row["old_price_rub"] = None
    actual = fingerprint(payload)
    assert "unpublished" not in json.dumps(actual)
    assert not compare_shapes(expected, actual, live=True)
    row.pop("old_price_rub")
    assert not compare_shapes(actual, fingerprint(payload), live=True)
    row["sizes"] = []
    assert not compare_shapes(expected, fingerprint(payload), live=True)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_widget_instances_and_seller_defined_map_keys_never_enter_shapes() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    # Unit inputs exercise the widget-prefix protocol, not a fabricated marketplace capture.
    measured = fingerprint({"widgetStates": {"webPrice-111-default": "x"}, "specs": {"private_key": "private"}})
    changed = fingerprint({"widgetStates": {"webPrice-222": "y"}, "specs": {"other_key": "other"}})
    assert measured == changed
    assert "widgetStates.webPrice" in measured
    assert "private" not in str(measured) and "111" not in str(measured)
    assert compare_shapes(measured, fingerprint({"widgetStates": {}, "specs": {}}))


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
async def test_observation_is_task_local_nested_and_restored_on_failure() -> None:
    from mcp_core.structural import watching

    seen: list[str] = []

    async def run(field: str) -> set[str]:
        names: set[str] = set()
        with watching(lambda kind, payload: names.update(payload)):
            await asyncio.sleep(0)  # task switch, no timing assumption
            R.validate_offer({field: 3})
        return names

    with pytest.raises(ValueError, match="stop"), watching(lambda kind, payload: seen.append(kind)):
        assert await asyncio.gather(run("price"), run("in_stock")) == [{"price"}, {"in_stock"}]
        R.validate_items([{"price_rub": 10}])
        raise ValueError("stop")
    R.validate_offer({"price_rub": 20})
    assert seen == ["search"]


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_live_card_can_have_no_specs_but_must_not_lose_the_field() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    # A product with zero attributes and a vanished extractor key are different facts.
    expected = fingerprint({"specs": [{"name": "weight", "value": "1"}]})
    assert not compare_shapes(expected, fingerprint({"specs": []}), live=True)
    assert compare_shapes(expected, fingerprint({}), live=True)
    assert compare_shapes(expected, fingerprint({"specs": "flattened"}), live=True)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_raw_family_presence_does_not_hide_a_new_level_of_nesting() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    payload = _listing()
    expected = fingerprint(payload)
    for row in payload["products"]:
        row["totalQuantity"] = {"value": row["totalQuantity"]}
    assert R.shape_drift_warning(payload, (("products[].totalQuantity",),), source="wb_search") is None
    assert any("totalQuantity" in p for p in compare_shapes(expected, fingerprint(payload), live=True, raw=True))


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_identity_cannot_become_wholly_null_even_if_prices_are_nullable() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    payload = _listing()
    expected = fingerprint(payload)
    for row in payload["products"]:
        row["id"] = None
    assert any("products[].id" in p for p in compare_shapes(expected, fingerprint(payload), live=True))


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
def test_repeated_search_shape_cannot_mask_the_chained_card_shape() -> None:
    from mcp_core.baselines import fingerprint, observations

    listing = _listing()
    path = Path(__file__).resolve().parents[2] / "wb-connector/tests/fixtures/card_v4_live.json"
    card = json.loads(path.read_text(encoding="utf-8"))
    with observations() as seen:
        R.shape_signature(listing)
        R.shape_signature(listing)
        R.shape_signature(card)
    assert seen["probe.raw"] == fingerprint(listing)
    assert seen["probe.raw_card"] == fingerprint(card)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_card_price_collections_keep_the_container_when_row_count_changes() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    # Empty versus populated in both directions, including a nested object.
    empty = fingerprint({"product": {"price_tiers": []}})
    populated = fingerprint({"product": {"price_tiers": [{"price_rub": 1}]}})
    assert not compare_shapes(populated, empty, live=True)
    assert not compare_shapes(empty, populated, live=True)
    assert compare_shapes(empty, fingerprint({"product": {}}), live=True)
    assert compare_shapes(empty, fingerprint({"product": {"price_tiers": {}}}), live=True)
    # A listing is not a card detail list. Empty neighbours do not excuse
    # a missing price in a populated collection on the same page.
    page = fingerprint({"items": [{"price_rub": 1, "price_tiers": [{"price_rub": 1}]}]})
    assert compare_shapes(page, fingerprint({"items": []}), live=True)
    mixed = fingerprint({"items": [{"price_rub": 1, "price_tiers": []}, {"price_rub": 2, "price_tiers": [{}]}]})
    assert any("price_tiers[].price_rub" in p for p in compare_shapes(page, mixed, live=True))


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_an_empty_detail_array_is_not_nullable() -> None:
    from mcp_core.baselines import compare_shapes, fingerprint

    expected = fingerprint({"wholesale_tiers": []})
    assert compare_shapes(expected, fingerprint({"wholesale_tiers": None}), live=True)
