"""Compare METRO listing/card prices on the checkout basis, not a normalized unit price.

START_MODULE_CONTRACT
PURPOSE: Prove that incompatible price terms cannot create a matrix price alert.
SCOPE: Synthetic stock rows through the METRO parsers and public models; fake probes and temporary files only.
DEPENDS: test_live_matrix.MatrixEdges, metro_connector parser and models_output, mcp_core.grocery_location, pytest.
LINKS: M-LIVE-MATRIX, R-LIVE-MATRIX.delta.
KEYWORDS: weighed goods, pack size, price denominator, false alarm.
START_MODULE_MAP
  _weighed             single synthetic METRO product with a known stock and checkout price
  _check_delta         observe the public matrix verdict, measurements, calls and price flag
  test_metro_*         weighed packs and partial or conflicting public terms
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from mcp_core.grocery_location import store_quote_warnings
from metro_connector import parser as metro
from metro_connector.models_output import MetaOut, MetroCardResponse, MetroProductOut, MetroSearchResponse

sys.path.insert(0, str(Path(__file__).parent))
from test_live_matrix import MatrixEdges
from test_live_matrix import matrix_edges as matrix_edges

_CHANGE = {"listing_rub": 100, "card_rub": 110}


def _weighed(price: int, kg: float) -> dict[str, Any]:
    product = {
        "id": 101,
        "article": 116033,
        "name": "Cheese",
        "packing": {"type": "кг", "size": kg},
        "stocks": [{"store_id": 10, "value": 3, "prices": {"price": price}}],
    }
    return {"data": {"search": {"products": {"total": 1, "products": [product]}}}}


def _check_delta(
    edge: MatrixEdges,
    capsys: pytest.CaptureFixture[str],
    listing: dict[str, Any],
    card: dict[str, Any],
    expected: dict[str, int] | None,
) -> None:
    edge.results["metro", "listing"] = listing
    edge.results["metro", "card"] = card
    assert edge.run("--only", "metro") == 0
    (row,) = edge.rows()
    assert [kind for _, kind, _ in edge.calls] == ["listing", "card"]
    assert edge.calls[1][2] == {"item_id_or_url": "116033"}
    assert row["state"] == row["listing"]["state"] == row["card"]["state"] == "healthy"
    assert row["listing"]["priced"] == row["card"]["priced"] == 1
    assert row["listing"]["requests"] == row["card"]["requests"] == 1
    assert row["listing_card_delta"] == expected
    assert ("; price_delta=yes" in capsys.readouterr().out) is (expected is not None)


@pytest.mark.req("R-LIVE-MATRIX.delta")
@pytest.mark.parametrize(
    "kg,price,basis,expected",
    [(1, 200, "per_kg", None), (0.75, 150, "per_pack", None), (0.5, 110, "per_pack", _CHANGE)],
    ids=["pack-vs-kg", "different-pack", "same-pack"],
)
def test_metro_delta_uses_the_parsed_checkout_basis(
    matrix_edges: MatrixEdges,
    capsys: pytest.CaptureFixture[str],
    kg: float,
    price: int,
    basis: str,
    expected: dict[str, int] | None,
) -> None:
    (first,) = metro.parse_search_payload(_weighed(100, 0.5))["items"]
    raw = metro.parse_card_payload(_weighed(price, kg), expected_field="article", expected_value="116033")["card"]
    listing = MetroSearchResponse(store_id=10, returned=1, items=[first])
    card = MetroCardResponse(store_id=10, **raw)
    assert first.quoted_store_id == card.quoted_store_id == 10
    assert (first.price_unit, first.weight_g) == ("per_pack", 500)
    assert (card.price_unit, card.pack_size) == (basis, kg)
    assert first.unit_price_basis == card.unit_price_basis == "per_kg"
    _check_delta(matrix_edges, capsys, listing.model_dump(mode="json"), card.model_dump(mode="json"), expected)


_PACK = {"price_unit": "per_pack", "pack_size": 0.5}
_ITEM = {"price_unit": "per_item", "unit": "шт", "pack_size": 1}
_KILO = {"price_unit": "per_kg", "unit": "кг"}


@pytest.mark.req("R-LIVE-MATRIX.delta")
@pytest.mark.parametrize(
    "listing_store,card_store,left,right,expected",
    [
        pytest.param(10, 10, _PACK, {}, None, id="listing-only"),
        pytest.param(10, 10, {}, _PACK, None, id="card-only"),
        pytest.param(10, 10, _PACK, _PACK | {"pack_size": 0.75}, None, id="pack-size-only"),
        pytest.param(10, 10, _KILO, {"price_unit": "per_item", "unit": "кг"}, None, id="basis-only"),
        pytest.param(10, 10, {"price_unit": "?"}, {"price_unit": "?"}, None, id="unknown-basis"),
        pytest.param(10, 10, _PACK, _PACK | {"weight_g": 500}, None, id="partial-weight"),
        pytest.param(10, 10, _ITEM | {"weight_g": 500}, _ITEM | {"weight_g": 500}, _CHANGE, id="same-weight"),
        pytest.param(10, 10, _PACK, {"price_unit": "per_pack"}, None, id="missing-size"),
        pytest.param(10, 10, {"price_unit": "per_pack"}, {"price_unit": "per_pack"}, None, id="unmeasured-pack"),
        pytest.param(10, 10, {"weight_g": 500}, {"weight_g": 500}, None, id="missing-basis"),
        pytest.param(10, 10, _ITEM | {"weight_g": 500}, _ITEM | {"weight_g": 400}, None, id="weight"),
        pytest.param(10, 10, _ITEM | {"volume_ml": 500}, _ITEM | {"volume_ml": 900}, None, id="volume"),
        pytest.param(10, 10, _ITEM, _ITEM | {"pack_size": True}, None, id="boolean-is-not-one"),
        pytest.param(10, 10, _PACK, _PACK | {"unit": "кг"}, None, id="partial-unit"),
        pytest.param(10, 10, _PACK, _PACK | {"unit_price_basis": "per_kg"}, None, id="partial-denominator"),
        pytest.param(
            10,
            10,
            _ITEM | {"unit_price_basis": "per_kg"},
            _ITEM | {"unit_price_basis": "per_l"},
            None,
            id="conflicting-denominators",
        ),
        pytest.param(10, 10, _ITEM, _ITEM | {"unit": "кг"}, None, id="different-units"),
        pytest.param(0, 0, _PACK, _PACK, None, id="invalid-store"),
        pytest.param(10, 10, {}, {}, _CHANGE, id="plain-same-store"),
        pytest.param(10, 11, _PACK, _PACK, None, id="different-stores"),
        pytest.param(None, 10, _PACK, _PACK, None, id="card-store-only"),
        pytest.param(10, None, _PACK, _PACK, None, id="listing-store-only"),
        pytest.param(None, None, _PACK, _PACK, None, id="unbound-pack"),
        pytest.param(10, 10, _PACK, _PACK | {"currency": "USD"}, None, id="foreign-price"),
        pytest.param(10, 10, _PACK | {"currency": "RUR"}, _PACK | {"currency": "RUB"}, _CHANGE, id="rubles"),
        pytest.param(10, 10, _ITEM, _ITEM, _CHANGE, id="same-piece"),
        pytest.param(10, 10, _KILO, _KILO, _CHANGE, id="same-kilogram"),
        pytest.param(None, None, {}, {}, _CHANGE, id="plain-prices"),
    ],
)
def test_metro_delta_needs_comparable_terms_not_just_a_matching_article(
    matrix_edges: MatrixEdges,
    capsys: pytest.CaptureFixture[str],
    listing_store: int | None,
    card_store: int | None,
    left: dict[str, Any],
    right: dict[str, Any],
    expected: dict[str, int] | None,
) -> None:
    identity = {"product_id": "101", "article": "116033"}
    listing: dict[str, Any] = {"items": [{**identity, "price_rub": 100, **left}]}
    card = {**identity, "price_rub": 110, **right}
    if listing_store is not None:
        listing["store_id"] = listing_store
    if card_store is not None:
        card["store_id"] = card_store
    _check_delta(matrix_edges, capsys, listing, card, expected)


@pytest.mark.req("R-LIVE-MATRIX.delta")
@pytest.mark.parametrize(
    "stores,expected",
    [((11, 10), None), ((11, 11), None), ((10, 11), _CHANGE)],
    ids=["first-store-conflicts", "both-stores-conflict", "sibling-store-conflicts"],
)
def test_metro_delta_respects_stock_evidence_for_the_first_quote(
    matrix_edges: MatrixEdges, stores: tuple[int, int], expected: dict[str, int] | None
) -> None:
    # The public listing carries the requested store and a warning, not its private stock ids.
    items = [
        MetroProductOut(product_id=str(101 + i), article=str(116033 + i), quoted_store_id=store, price_rub=100, **_ITEM)
        for i, store in enumerate(stores)
    ]
    warnings = store_quote_warnings("metro", 10, (item.quoted_store_id for item in items))
    listing = MetroSearchResponse(store_id=10, returned=2, items=items, meta=MetaOut(healthy=False, warnings=warnings))
    card = MetroCardResponse(store_id=10, product_id="101", article="116033", price_rub=110, **_ITEM)
    matrix_edges.results["metro", "listing"] = listing.model_dump(mode="json")
    matrix_edges.results["metro", "card"] = card.model_dump(mode="json")
    assert matrix_edges.run("--only", "metro") == 0
    (row,) = matrix_edges.rows()
    assert row["state"] == "healthy" and len(matrix_edges.calls) == 2
    assert row["listing"]["priced"] == 2 and row["card"]["priced"] == 1
    assert row["listing_card_delta"] == expected
