"""Grocery targets use validated public selectors only, and never escape a request.

START_MODULE_CONTRACT
PURPOSE: Pin target precedence, per-source validation and request-local privacy.
SCOPE: Pure domain values and overlapping tasks; no connector import or external I/O.
DEPENDS: mcp_core.grocery_location; mcp_core.sources; pytest; asyncio.
LINKS: M-GROCERY-LOCATION; R-GROCERY-LOCATION; R-INPUT-TRUST; R-NO-PERSONAL-DATA.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Registry completeness, normalization, rejection, restoration and concurrency.
END_MODULE_MAP
"""

import asyncio

import pytest
from mcp_core.sources import CATEGORY_PRESETS


@pytest.mark.req("R-GROCERY-LOCATION", "R-GROCERY-LOCATION.routing")
def test_capabilities_cover_actual_grocers_only():
    from mcp_core.grocery_location import GROCERY_CAPABILITIES

    assert set(GROCERY_CAPABILITIES) == set(CATEGORY_PRESETS["grocery"])
    assert GROCERY_CAPABILITIES["auchan"] == "merchant_id"
    assert GROCERY_CAPABILITIES["metro"] == "store_id"
    assert GROCERY_CAPABILITIES["magnit"] == "store_code"
    assert GROCERY_CAPABILITIES["globus"] == "observed_store"
    assert GROCERY_CAPABILITIES["lenta"] == "observed_region_store"
    assert GROCERY_CAPABILITIES["yandex_eda"] == "coordinates_or_place_slug"
    assert GROCERY_CAPABILITIES["lavka"] == "coordinates_fixed_city"
    assert GROCERY_CAPABILITIES["vkusvill"] == "unreported"
    for source in ("av", "dixy", "pyaterochka", "perekrestok"):
        assert GROCERY_CAPABILITIES[source] == "browser_unreported"


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy")
def test_explicit_request_replaces_default_as_one_immutable_target():
    from mcp_core.grocery_location import normalize_location

    default = '{"region":"R1","stores":{"metro":10,"magnit":"007"}}'
    legacy = normalize_location(None)
    assert legacy.origin == "connector" and not legacy.region and legacy.coordinates is None
    configured = normalize_location(None, default=default)
    assert configured.origin == "default" and configured.region == "r1"
    assert configured.store_for("metro") == "10" and configured.store_for("magnit") == "007"
    stores = {"auchan": "3", "lenta": 124, "globus": 5011, "yandex_eda": "perekryostok_dn3hm"}
    requested = normalize_location({"lat": 1.2345678, "lon": -2.3456789, "stores": stores}, default=default)
    stores.clear()
    assert requested.origin == "request" and not requested.region and not requested.store_for("metro")
    assert requested.store_for("auchan") == "3" and requested.store_for("lenta") == "124"
    assert requested.store_for("globus") == "5011" and requested.store_for("yandex_eda") == "perekryostok_dn3hm"
    assert requested.coordinates == (1.2345678, -2.3456789)
    assert "1.2345678" not in repr(requested) and "2.3456789" not in repr(requested)
    assert normalize_location(" Москва ", default="broken default").region == "moscow"
    assert normalize_location(None, default="moscow").region == "moscow"


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "private street, 99",
        "R1\n",
        "R1/../../path",
        "R" * 2000,
        False,
        [],
        {},
        {"address": "private street, 99"},
        {"region": 42},
        {"region": "private street 99"},
        {"lat": 1},
        {"lon": 1},
        {"lat": True, "lon": 1},
        {"lat": "1", "lon": 2},
        {"lat": float("nan"), "lon": 0},
        {"lat": 0, "lon": float("inf")},
        {"lat": 91, "lon": 1},
        {"lat": 1, "lon": -181},
        {"stores": []},
        {"stores": {}},
        {"stores": {"unknown": 123}},
        {"stores": {"lavka": 42}},
        {"stores": {"metro": True}},
        {"stores": {"metro": 1.2}},
        {"stores": {"auchan": 100000}},
        {"stores": {"globus": -1}},
        {"stores": {"lenta": "0"}},
        {"stores": {"magnit": "000"}},
        {"stores": {"magnit": "12"}},
        {"stores": {"magnit": "１２３"}},
        {"stores": {"yandex_eda": "../place"}},
        {"stores": {"yandex_eda": "x" * 121}},
    ],
)
def test_invalid_location_never_becomes_a_fallback_or_an_echo(value):
    from mcp_core.grocery_location import normalize_location

    with pytest.raises(ValueError, match="location") as exc:
        normalize_location(value, default="R1")
    assert "private" not in str(exc.value)


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy")
@pytest.mark.parametrize("value", ['{"region":"R1","region":"R2"}', '{"stores":{"metro":2,"metro":3}}', '{"private"'])
def test_duplicate_or_broken_configuration_is_not_last_write_wins(value):
    from mcp_core.grocery_location import normalize_location

    with pytest.raises(ValueError, match="location") as exc:
        normalize_location(None, default=value)
    assert "private" not in str(exc.value)


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
async def test_concurrent_locations_restore_on_exception_and_cancellation():
    from mcp_core.grocery_location import current_location, normalize_location, use_location

    entered = asyncio.Barrier(2)

    async def scoped(region):
        with use_location(normalize_location(region)):
            await asyncio.wait_for(entered.wait(), timeout=3)
            with pytest.raises(asyncio.CancelledError):
                with use_location(normalize_location("R3")):
                    assert current_location().region == "r3"
                    raise asyncio.CancelledError
            return current_location().region

    assert await asyncio.gather(scoped("R1"), scoped("R2")) == ["r1", "r2"]
    with pytest.raises(ValueError, match="after validation"):
        with use_location(normalize_location("R1")):
            raise ValueError("after validation")
    assert current_location().origin == "connector"
