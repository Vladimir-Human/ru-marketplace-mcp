"""Structural regressions independent of any connector or live transport."""
# START_MODULE_CONTRACT
# PURPOSE: Keep malformed cells visible even when other rows still satisfy the baseline.
# SCOPE: Mutate the captured WB listing and typed card projections only.
# DEPENDS: pytest; mcp_core.baselines; stdlib json,pathlib.
# LINKS: M-BASELINES; R-GOLDEN-BASELINES.compare.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Distinguish mixed scalar/container rows, empty dimensions and legal variants.
# END_MODULE_MAP

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp_core.baselines import compare_shapes, fingerprint


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
@pytest.mark.parametrize("array", [False, True])
def test_single_retyped_cell_is_not_hidden_by_other_identical_rows(array: bool) -> None:
    path = Path(__file__).resolve().parents[2] / "wb-connector/tests/fixtures/search_v9_live.json"
    listing = json.loads(path.read_text(encoding="utf-8"))
    expected = fingerprint(listing)
    row = listing["products"][0]
    row["name"] = [row["name"]] if array else {"value": row["name"]}
    actual = fingerprint(listing)
    assert actual["products[].name"] == expected["products[].name"] == "str"
    assert any("products[].name" in issue for issue in compare_shapes(expected, actual, live=True, raw=True))
    assert not compare_shapes(actual, actual, live=True), "a reviewed mixed type remains valid"


@pytest.mark.req("R-GOLDEN-BASELINES.replay")
@pytest.mark.parametrize("layer", ["card", "probe.card", "schema.card"])
def test_a_card_reference_cannot_be_a_status_only_or_impossible_map(layer: str) -> None:
    from mcp_core.baseline_catalog import load_catalog, read_candidates

    source = "ozon" if layer == "schema.card" else "wildberries"
    row = load_catalog()["sources"][source]
    candidate = {source: {key: row[key] for key in ("fixtures", "layers")}}
    for shape in ({"status": "str"}, {"title": "object", "price_rub": "number"}, {"title": "str", "price": "object"}):
        candidate[source]["layers"][layer] = shape
        with pytest.raises(ValueError, match="card"):
            read_candidates(json.dumps(candidate).encode(), source)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_aggregate_card_with_no_shop_rows_is_not_an_empty_listing() -> None:
    from mcp_core.baseline_catalog import load_catalog

    expected = load_catalog()["sources"]["priceru"]["layers"]["card"]
    unlisted = {k: v for k, v in expected.items() if not k.startswith("offers[]")}
    unlisted["price_rub"] = "null"
    assert not compare_shapes(expected, {**unlisted, "offers": "array"}, live=True)
    assert compare_shapes(expected, unlisted, live=True)
    assert compare_shapes(expected, {**unlisted, "offers[]": "object"}, live=True)
    assert compare_shapes({"offers[].price_rub": "number"}, {"offers": "array"}, live=True)


@pytest.mark.req("R-GOLDEN-BASELINES.compare")
def test_null_only_captured_price_does_not_accept_a_container_as_a_new_price() -> None:
    expected = fingerprint({"title": "product", "price_rub": None})
    assert not compare_shapes(expected, fingerprint({"title": "other", "price_rub": 12}), live=True)
    assert compare_shapes(expected, fingerprint({"title": "product", "price_rub": {"value": 12}}), live=True)
    assert compare_shapes(expected, fingerprint({"title": "product", "price_rub": {}}), live=True)


@pytest.mark.req("R-GOLDEN-BASELINES.replay")
def test_seller_reputation_projection_is_specific_to_profile_responses() -> None:
    from mcp_core.baseline_catalog import load_catalog, read_candidates

    profile = load_catalog()["sources"]["avito"]
    assert "seller.rating_count" in profile["layers"]["seller"]
    assert not any(path.startswith("seller.") for path in fingerprint({"title": "x", "seller": {"rating_score": 4}}))
    # A profile status without either reputation binding does not verify the parser.
    candidate = {"avito": {key: profile[key] for key in ("fixtures", "layers")}}
    candidate["avito"]["layers"]["seller"] = {"status": "str"}
    with pytest.raises(ValueError, match="seller"):
        read_candidates(json.dumps(candidate).encode(), "avito")
