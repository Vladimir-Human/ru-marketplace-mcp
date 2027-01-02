"""Local operator coverage cannot confer a checkout or delivery claim."""

# START_MODULE_CONTRACT
# PURPOSE: Exercise one zone binding through the price, basket and card paths, with retained branch and privacy checks.
# SCOPE: In-process tools, pinned public search captures and offline transport replacements only.
# DEPENDS: compare_connector.server, grocery_location; mcp_core.cache, grocery_location; fastmcp; pytest.
# LINKS: M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.zones; R-GROCERY-LOCATION.privacy; R-COMPARE-BASKET.store.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Non-leaking selection, source allowlist, quote identity, concurrent areas, exact point caches and failures.
# END_MODULE_MAP

import asyncio
import json

import pytest
from compare_connector import server
from compare_connector.grocery_location import card_arguments, grocery_location
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.grocery_location import current_location

from .test_image_url import _fixture

_LABEL = "privateRouteB"
_BOUNDS = [1, -3, 2, -2]
_POINT = {"lat": 1.234541, "lon": -2.345678}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in (
        "MARKETPLACE_SOURCES",
        "COMPARE_AUTO_CBR_FX",
        "COMPARE_GROCERY_LOCATION",
        "COMPARE_GROCERY_ZONES",
        "MCP_PRICE_HISTORY",
        "MCP_PRICE_HISTORY_DB",
        "MARKETPLACE_PRICE_HISTORY_DB",
    ):
        monkeypatch.delenv(name, raising=False)


def _set_area(monkeypatch, **rule):
    raw = json.dumps({_LABEL: {"bounds": _BOUNDS, **rule}})
    monkeypatch.setenv("COMPARE_GROCERY_ZONES", raw)


def _load(name, filename):
    return json.loads(_fixture(name, filename).read_text(encoding="utf-8"))


def _private(text):
    for secret in (_LABEL.lower(), "1.23454", "2.345678", "private street", "secret_label"):
        assert secret not in text.lower()


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
async def test_public_prices_and_basket_choose_same_merchant_but_retain_stock_node(monkeypatch, caplog):
    native = server.SOURCES["auchan"]
    calls = []

    async def read(method, url, label, **kwargs):
        calls.append(url)
        return _load("auchan", "search_milk_live.json")

    monkeypatch.setattr(native, "_fetch_json", read)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update={"merchant_id": 7}))
    _set_area(monkeypatch, stores={"auchan": 3})
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", json.dumps({"zone": _LABEL}))
    async with Client(server.mcp) as client:
        prices = await client.call_tool("compare_prices", {"query": "молоко", "sources": ["auchan"]})
        basket = await client.call_tool(
            "compare_basket", {"items": ["молоко", "сыр"], "sources": ["auchan"], "options": {"location": _POINT}}
        )
    assert len(calls) == 3 and all("merchantId=3&" in url for url in calls)
    data, order = prices.structured_content, basket.structured_content
    for origin, location in [
        ("default", data["source_outcomes"][0]["location"]),
        ("request", order["locations"]["auchan"]),
    ]:
        assert location["origin"] == origin and location["reason"].startswith("configured_zone_")
        assert location["status"] == "observed" and location["delivery_available"] is None
        assert location["selected_id"] == "3" and location["store_keys"] == ["18"]
    assert {o["store_key"] for o in data["offers"]} == {"18"}
    with grocery_location({"zone": _LABEL}):
        assert card_arguments("auchan") == {"merchant_id": 3}
    assert card_arguments("auchan") == {} and native._settings.merchant_id == 7
    _private(json.dumps([data, order, calls]) + caplog.text)


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
async def test_unlisted_sources_cannot_fall_back_to_city_or_receive_a_point(monkeypatch):
    _set_area(monkeypatch, region="moscow", stores={"magnit": "992301"})
    unseen = ["metro", "auchan", "lenta", "lavka", "yandex_eda", "globus", "vkusvill"]
    calls = []

    async def forbidden(**kwargs):
        pytest.fail("unlisted source queried")

    async def magnit(query, *, store_code, **kwargs):
        calls.append(store_code)
        return _load("magnit", "search_milk.json")

    for source in unseen:
        monkeypatch.setattr(server.SOURCES[source], f"{source}_search", forbidden)
    monkeypatch.setattr(server.SOURCES["magnit"], "_fetch_search_json", magnit)
    for location in ({"zone": _LABEL}, _POINT):
        result = await server.compare_prices("молоко", sources=["magnit", *unseen], options={"location": location})
        assert not result.complete and {row.source for row in result.offers} == {"magnit"}
        for outcome in result.source_outcomes:
            if outcome.source != "magnit":
                assert not outcome.observed_at and outcome.status != "ok"
                assert outcome.location.status == "unresolved" and outcome.location.delivery_available is None
    assert calls == ["992301", "992301"]
    with grocery_location({"zone": _LABEL}), pytest.raises(ToolError):
        card_arguments("metro")


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
async def test_concurrent_points_straddling_a_boundary_do_not_share_branch_or_settings(monkeypatch):
    rules = {
        "a": {"bounds": [1, -3, 1.2345412, -2], "stores": {"magnit": "992301"}},
        "b": {"bounds": [1.2345418, -3, 2, -2], "stores": {"magnit": "992302"}},
    }
    monkeypatch.setenv("COMPARE_GROCERY_ZONES", json.dumps(rules))
    barrier = asyncio.Barrier(2)

    async def priced(query, *, store_code, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=3)
        assert card_arguments("magnit") == {"store_code": store_code}
        captured = _load("magnit", "search_milk.json")
        # Only the reported point varies; product, pack, price and availability are untouched.
        for row in captured["items"]:
            row["storeCode"] = store_code
        return captured

    monkeypatch.setattr(server.SOURCES["magnit"], "_fetch_search_json", priced)
    before = current_location()
    first, second = await asyncio.gather(
        *(
            server.compare_prices("молоко", sources=["magnit"], options={"location": {**_POINT, "lat": lat}})
            for lat in (1.234541, 1.234542)
        )
    )
    assert {offer.store_key for offer in first.offers} == {"992301"}
    assert {offer.store_key for offer in second.offers} == {"992302"}
    assert current_location() is before and not card_arguments("magnit")


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
async def test_a_configured_branch_cannot_overrule_actual_conflicting_stock(monkeypatch):
    _set_area(monkeypatch, stores={"metro": 11})
    ids = []

    async def captured(label, *, variables, **kwargs):
        ids.append(variables["storeId"])
        return _load("metro", "search_milk_live.json")  # All stock rows are from store 10.

    monkeypatch.setattr(server.SOURCES["metro"], "_post_graphql", captured)
    result = await server.compare_prices("молоко", sources=["metro"], options={"location": _POINT})
    assert ids == [11] and not result.offers and not result.complete
    location = result.source_outcomes[0].location
    assert location.status == "mismatch" and location.selected_id == "11" and location.store_keys == ["10"]
    assert location.delivery_available is None


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-COMPARE-BASKET.store", "R-GROCERY-LOCATION.privacy")
async def test_one_area_does_not_merge_two_eda_places_and_nearby_points_keep_distinct_caches(monkeypatch, caplog):
    native = server.SOURCES["yandex_eda"]
    calls = []
    files = {"молоко": "search_milk.json", "яблоки": "search_apples.json"}

    async def replay(url, label, body):
        calls.append((body["text"], body["location"]))
        return _load("yandex_eda", files[body["text"]])

    monkeypatch.setattr(native, "_post_json", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))
    _set_area(monkeypatch, point_sources=["yandex_eda"], **_POINT)
    basket = await server.compare_basket(
        list(files), sources=["yandex_eda"], per_source_limit=4, options={"location": {"zone": _LABEL}}
    )
    assert basket.split_basket_total_rub == 200 and basket.best_single_store_total_rub == 255
    assert [line.best_offer.store_key for line in basket.items] == ["pyaterochka_qygwe", "pyaterochka_pocwr"]
    assert [row.store_key for row in basket.single_store_totals if row.complete_coverage] == ["perekryostok_dn3hm"]
    assert basket.locations["yandex_eda"].delivery_available is None
    assert len(calls) == 2 and all(point == {"latitude": 1.234541, "longitude": -2.345678} for _, point in calls)
    for lat in (1.234542, 1.234541):
        result = await server.compare_prices(
            "молоко",
            sources=["yandex_eda"],
            per_source_limit=4,
            options={"location": {"zone": _LABEL, **_POINT, "lat": lat}},
        )
        _private(result.model_dump_json())
    assert len(calls) == 3 and calls[-1][1] == {"latitude": 1.234542, "longitude": -2.345678}
    _private(basket.model_dump_json() + caplog.text)


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy")
@pytest.mark.parametrize(
    ("settings", "location"),
    [
        ('{"secret_label": {"private street":99}}', _POINT),
        (json.dumps({_LABEL: {"bounds": _BOUNDS, "stores": {"metro": 11}}}), {"lat": 3, "lon": -2.34}),
        (json.dumps({_LABEL: {"bounds": _BOUNDS, "stores": {"metro": 11}}}), {**_POINT, "stores": {"metro": 10}}),
    ],
)
async def test_bad_config_unknown_area_or_override_stops_both_tools_before_fanout(
    monkeypatch, caplog, settings, location
):
    async def forbidden(*args, **kwargs):
        pytest.fail("invalid target reached source dispatch")

    monkeypatch.setattr(server, "_run_source", forbidden)
    monkeypatch.setenv("COMPARE_GROCERY_ZONES", settings)
    async with Client(server.mcp) as client:
        for name, args in (("compare_prices", {"query": "молоко"}), ("compare_basket", {"items": ["молоко", "чай"]})):
            reply = await client.call_tool(
                name, {**args, "sources": ["metro"], "options": {"location": location}}, raise_on_error=False
            )
            assert reply.is_error and reply.structured_content is None
            assert "bad_request" in reply.content[0].text
            _private(reply.content[0].text + caplog.text)
    assert current_location().origin == "connector"
