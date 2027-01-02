"""Pure local area assignment. No addresses, discovery, persistence or network."""

# START_MODULE_CONTRACT
# PURPOSE: Pin the bounded area grammar and keep atlas matching separate from checkout evidence.
# SCOPE: Synthetic rectangles, opaque labels and native selector grammar only.
# DEPENDS: mcp_core.grocery_location, mcp_core.grocery_zones; pytest; stdlib json.
# LINKS: M-GROCERY-ZONES; R-GROCERY-LOCATION.zones; R-GROCERY-LOCATION.input; R-GROCERY-LOCATION.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Exact closed bounds, unique assignment, private labels, strict config and matching-only overrides.
# END_MODULE_MAP

import json

import pytest
from mcp_core.grocery_location import normalize_location, use_location

_WEST = {"bounds": [1, 2, 2, 3], "region": "R1", "stores": {"metro": 11, "magnit": "007"}}
_EAST = {"bounds": [1, 4, 2, 5], "stores": {"metro": 12}}
_ZONES = json.dumps({"routeA": _WEST, "routeB": _EAST})


def _resolve(value, config=_ZONES):
    from mcp_core.grocery_zones import resolve_zone

    return resolve_zone(normalize_location(value), config)


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.privacy")
def test_zone_is_a_private_selection_not_a_geocoded_point():
    from mcp_core.grocery_zones import resolve_zone

    pending = normalize_location(None, default='{"zone":"ROUTEa"}')
    assert "routea" not in repr(pending).lower()
    with pytest.raises(ValueError, match="location"):
        with use_location(pending):
            pytest.fail("unresolved labels must not be bound")
    chosen = resolve_zone(pending, _ZONES)
    assert chosen.origin == "default" and chosen.region == "r1" and chosen.coordinates is None
    assert chosen.store_for("magnit") == "007" and chosen.store_for("metro") == "11"
    assert chosen.zone_sources == {"metro", "magnit"} and not chosen.zone
    assert not _resolve({"zone": "routeB"}).store_for("magnit")
    assert _resolve({"lat": 1, "lon": 2}).store_for("metro") == "11"
    assert _resolve({"lat": 2, "lon": 5}).store_for("metro") == "12"
    confirmed = _resolve({"zone": "routeA", "lat": 2, "lon": 3, "region": "r1", "stores": {"metro": "11"}})
    assert confirmed.stores == chosen.stores and confirmed.coordinates == (2, 3)
    # An unrelated target never opts in or inherits a default from the atlas.
    assert _resolve("R1", "invalid") == normalize_location("R1")
    assert _resolve({"stores": {"metro": 9}}, "invalid").store_for("metro") == "9"
    assert _resolve({"lat": 1, "lon": 4}, None) == normalize_location({"lat": 1, "lon": 4})


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.input", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "value",
    [
        {"zone": "unknown"},
        {"zone": "private street, 99"},
        {"zone": "a" * 25},
        {"zone": False},
        {"zone": ""},
        {"zone": "routeA", "lat": 1, "lon": 5},
        {"lat": 1, "lon": 3.0000001},
        {"zone": "routeA", "stores": {"metro": 12}},
        {"zone": "routeA", "region": "R2"},
        {"lat": 1, "lon": 2, "stores": {"auchan": 3}},
        {"zone": "routeA", "point_sources": ["lavka"]},
    ],
)
def test_no_nearest_area_or_widening_an_operator_rule(value):
    with pytest.raises(ValueError, match="location") as exc:
        _resolve(value)
    assert not any(raw in str(exc.value) for raw in ("routeA", "unknown", "street", "3.0000001"))


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy")
@pytest.mark.parametrize(
    "other",
    [
        {**_EAST, "bounds": [1, 2.5, 2, 4]},
        {**_EAST, "bounds": [2, 3, 3, 4]},
        {**_EAST, "bounds": [1.2, 2.1, 1.3, 2.8]},
        {**_EAST, "bounds": [0, 0, 4, 6]},
        {**_EAST, "bounds": [1, 4, 1, 5]},
        {**_EAST, "bounds": [1, 5, 2, 4]},
        {**_EAST, "bounds": [1, 4, 91, 5]},
        {**_EAST, "bounds": [1, 4, 2, 181]},
        {**_EAST, "bounds": [True, 4, 2, 5]},
        {**_EAST, "bounds": [1, "4", 2, 5]},
        {**_EAST, "bounds": [1, 4, float("nan"), 5]},
        {**_EAST, "bounds": [1, 4, 2, float("inf")]},
        {**_EAST, "bounds": [1, 2]},
        {"bounds": [1, 4, 2, 5]},
        {"stores": {"metro": 11}},
        {**_EAST, "address": "private street, 99"},
        {**_EAST, "region": "private street, 99"},
        {**_EAST, "lat": 1},
        {**_EAST, "lat": 1.543219, "lon": 3.1},
        {**_EAST, "stores": {"metro": True}},
        {**_EAST, "stores": {"lavka": 1}},
        {**_EAST, "stores": {"metro": 10}, "region": "R2"},
        {**_EAST, "point_sources": ["lavka", "lavka"]},
        {**_EAST, "point_sources": ["metro"]},
        {**_EAST, "point_sources": ["lavka"], "region": "R2"},
        {**_EAST, "point_sources": [["lavka"]]},
        {**_EAST, "point_sources": "lavka"},
        {**_EAST, "delivery_available": True},
    ],
)
def test_validate_all_areas_including_unselected_rules(other):
    config = json.dumps({"routeA": _WEST, "routeB": other})
    with pytest.raises(ValueError, match="location") as exc:
        _resolve({"zone": "routeA"}, config)
    assert not any(raw in str(exc.value) for raw in ("routeA", "routeB", "street", "1.543219", "007"))


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.input")
@pytest.mark.parametrize(
    "config",
    [
        None,
        "",
        "[]",
        "{}",
        "{",
        " " * 16384 + _ZONES,
        json.dumps({"routeA": _WEST, "ROUTEa": _EAST}),
        json.dumps({"private street, 99": _WEST}),
        '{"routeA":{"bounds":[1,2,2,3],"stores":{"metro":10,"metro":11}}}',
        '{"routeA":{"bounds":[1,2,2,3],"stores":{"metro":10}},"routeA":{"bounds":[1,4,2,5],"stores":{"metro":11}}}',
        json.dumps({"routeA": _WEST, **{f"z{n}": {**_WEST, "bounds": [1, 2 * n, 2, 2 * n + 1]} for n in range(3, 35)}}),
    ],
)
def test_missing_malformed_oversize_or_duplicate_configuration_is_closed(config):
    with pytest.raises(ValueError, match="location"):
        _resolve({"zone": "routeA"}, config)


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.privacy")
def test_coordinate_sources_need_an_explicit_in_area_point_without_centroid_or_city_fallback():
    rule = {"bounds": [1, 2, 2, 3], "point_sources": ["yandex_eda", "lavka"]}
    with pytest.raises(ValueError, match="location"):
        _resolve({"zone": "z1"}, json.dumps({"z1": rule}))
    point = _resolve({"lat": 1.123456, "lon": 2.123456}, json.dumps({"z1": rule}))
    assert point.zone_sources == {"yandex_eda", "lavka"} and point.coordinates == (1.123456, 2.123456)
    assert "1.123456" not in repr(point) and "2.123456" not in repr(point)
