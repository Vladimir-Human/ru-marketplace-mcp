"""Real grocery captures through native adapters with offline request boundaries.

START_MODULE_CONTRACT
PURPOSE: Compare checkout points, preserve requested vs quoted ids, never assert address delivery from stock.
SCOPE: Pinned captures, domain controls and simulated I/O only. No browser or marketplace access.
DEPENDS: compare_connector.grocery_location, server; mcp_core.cache; pytest; httpx.MockTransport.
LINKS: M-COMPARE-GROCERY-LOCATION; M-ADAPTERS-GROCERY; R-GROCERY-LOCATION; R-COMPARE-BASKET.store.
       M-YANDEX-EDA-PARSER; R-YANDEX-EDA-CONNECTOR.prices; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_eda_strict_ranking_requires_item_stock: A store opening cannot qualify an unconfirmed item.
  test_*: Legacy and targeted searches, conflicting/unknown locations, concurrency, cache and privacy.
END_MODULE_MAP
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from compare_connector import server
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.errors import TransportDownError
from mcp_core.sources import CATEGORY_PRESETS

from .test_image_url import _fixture, _native_response


def _capture(source, filename="search_milk.json"):
    return json.loads(_fixture(source, filename).read_text(encoding="utf-8"))


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store", "R-FIXTURES")
@pytest.mark.parametrize("source", CATEGORY_PRESETS["grocery"])
async def test_existing_search_keeps_price_and_reports_native_scope(monkeypatch, source):
    # Use the existing parser/typed-answer replay for every registered grocer. No fake prices.
    tool, reply = _native_response(source)

    async def captured(**kwargs):
        assert not set(kwargs).intersection({"place_slug", "merchant_id", "store_id", "store_code", "location"})
        return reply

    monkeypatch.setitem(server.SOURCES, source, SimpleNamespace(**{tool: captured}))
    outcome, offers = await server._run_source(source, "молоко", 1)
    assert outcome.status == "ok" and len(offers) == 1
    first = offers[0]
    assert first.price_rub == reply.items[0].price_rub
    # The typed Globus replay does not supply its SSR context; the full search below does.
    keys = {"magnit": "992301", "metro": "10", "lenta": "124", "auchan": "18", "yandex_eda": "perekryostok_dn3hm"}
    assert first.store_key == keys.get(source, "")
    assert any("location" in w and source in w for w in outcome.warnings)
    from compare_connector.grocery_location import location_evidence

    evidence = location_evidence(source, offers, outcome)
    assert evidence.origin == "connector" and evidence.delivery_available is None
    assert evidence.store_keys == ([first.store_key] if first.store_key else [])
    assert evidence.price_scope == ("store" if first.store_key else "unknown")
    if source in ("av", "dixy", "perekrestok", "pyaterochka", "vkusvill"):
        assert evidence.status == "unresolved"


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store", "R-TOOL-SCHEMA")
async def test_auchan_merchant_and_stock_store_have_different_namespaces(monkeypatch):
    native = server.SOURCES["auchan"]
    sent = []

    async def replay(method, url, label, **kwargs):
        sent.append(url)
        return _capture("auchan", "search_milk_live.json")

    monkeypatch.setattr(native, "_fetch_json", replay)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update={"merchant_id": 3}))
    result = await native.auchan_search(query="молоко")
    assert result.merchant_id == 3 and result.items[0].quoted_store_id == 18
    assert "quoted_store_id" not in result.model_dump_json()
    _, batch = await server._run_source("auchan", "молоко", 4)
    assert batch and {offer.store_key for offer in batch} == {"18"}
    assert all("merchantId=3&" in url for url in sent)
    from compare_connector.grocery_location import location_evidence

    assert location_evidence("auchan", batch).selected_id == "3"


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-NO-FABRICATION", "R-TOOL-SCHEMA")
async def test_requested_code_is_not_evidence_on_a_magnit_row(monkeypatch):
    native = server.SOURCES["magnit"]
    raw = _capture("magnit")
    del raw["items"][0]["storeCode"]

    async def replay(*args, **kwargs):
        return raw

    monkeypatch.setattr(native, "_fetch_search_json", replay)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update={"store_code": "992301"}))
    result = await native.magnit_search(query="молоко")
    assert result.items[0].store_code == "992301"  # legacy wire representation
    assert "quoted_store_code" not in result.model_dump_json()
    _, batch = await server._run_source("magnit", "молоко", 2)
    assert [offer.store_key for offer in batch] == ["", "992301"]
    assert result.items[0].quoted_store_code is None and result.items[1].quoted_store_code == "992301"


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
@pytest.mark.parametrize(
    ("source", "fetch", "name", "settings"),
    [
        ("magnit", "_fetch_search_json", "search_milk.json", {"store_code": "992302"}),
        ("metro", "_post_graphql", "search_milk_live.json", {"store_id": 11}),
    ],
)
async def test_quoted_store_mismatch_is_not_a_clean_empty_result(monkeypatch, source, fetch, name, settings):
    native = server.SOURCES[source]

    async def replay(*args, **kwargs):
        return _capture(source, name)

    monkeypatch.setattr(native, fetch, replay)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update=settings))
    outcome, batch = await server._run_source(source, "молоко", 1)
    assert not batch and outcome.status != "ok"
    assert any(w.startswith("store_mismatch:") for w in outcome.warnings)
    from compare_connector.grocery_location import location_evidence

    evidence = location_evidence(source, batch)
    assert evidence.status == "mismatch" and evidence.delivery_available is None


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
async def test_invalid_metro_stock_point_is_not_treated_like_an_absent_key(monkeypatch):
    native = server.SOURCES["metro"]
    raw = _capture("metro", "search_milk_live.json")
    raw["data"]["search"]["products"]["products"][0]["stocks"][0]["store_id"] = 0

    async def replay(*args, **kwargs):
        return raw

    monkeypatch.setattr(native, "_post_graphql", replay)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update={"store_id": 10}))
    outcome, batch = await server._run_source("metro", "молоко", 1)
    assert not batch and outcome.status != "ok"
    assert any(w.startswith("store_mismatch:") for w in outcome.warnings)


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-CACHE-VALIDATED", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("source", "transport", "selection"),
    [("metro", "_request_raw", {"store_id": 11}), ("magnit", "_request_json", {"store_code": "992302"})],
)
async def test_native_store_mismatch_is_diagnosed_and_not_cached(monkeypatch, source, transport, selection):
    native = server.SOURCES[source]
    search = getattr(native, f"{source}_search")
    calls = []

    async def replay(method, url, *args, **kwargs):
        calls.append(url)
        if source == "metro":
            return 200, _fixture(source, "search_milk_live.json").read_text(encoding="utf-8")
        return _capture(source)

    monkeypatch.setattr(native, transport, replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))
    results = [await search(query="молоко", limit=1, **selection) for _ in range(2)]
    assert len(calls) == 2
    for result in results:
        assert not result.meta.healthy and any(w.startswith("store_mismatch:") for w in result.meta.warnings)


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence", "R-CACHE-VALIDATED")
async def test_lenta_observes_but_does_not_switch_browser_region_or_reuse_another_query_context(monkeypatch):
    native = server.SOURCES["lenta"]
    regions = iter(("R1", "R2", "R2"))

    async def replay(*args, **kwargs):
        return 200, _fixture("lenta", "search_milk.json").read_text(encoding="utf-8"), next(regions)

    monkeypatch.setattr(native, "_cdp_api_call", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))
    first, _ = await server._run_source("lenta", "молоко", 2)
    assert first.region == "R1"
    from compare_connector.grocery_location import grocery_location, location_evidence

    with grocery_location({"region": "r2", "stores": {"lenta": 124}}):
        matching, offers = await server._run_source("lenta", "молоко", 2)
        assert matching.region == "R2" and [row.store_key for row in offers] == ["124", "124"]
        assert location_evidence("lenta", offers).status == "observed"
    with grocery_location("R1"):
        conflict, rejected = await server._run_source("lenta", "молоко", 2)
        assert not rejected and conflict.status != "ok" and conflict.region == "R2"
        assert location_evidence("lenta", rejected).reason == "region_mismatch"


@pytest.mark.req("R-GROCERY-LOCATION.privacy", "R-NO-PERSONAL-DATA")
async def test_malformed_region_stays_out_of_native_output_and_diagnostics(monkeypatch, caplog):
    native = server.SOURCES["lenta"]

    async def replay(*args, **kwargs):
        return _capture("lenta"), "private street, 99"

    monkeypatch.setattr(native, "_fetch_search_json", replay)
    native_result = await native.lenta_search(query="молоко")
    assert native_result.region == "" and "private street" not in native_result.model_dump_json()
    assert "private street" not in caplog.text


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy", "R-ERRORS")
def test_compare_binding_uses_one_validated_target_and_no_address_in_errors(monkeypatch):
    from compare_connector.grocery_location import grocery_location
    from mcp_core.grocery_location import current_location

    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", '{"stores":{"metro":10}}')
    with grocery_location(None):
        assert current_location().origin == "default" and current_location().store_for("metro") == "10"
        with grocery_location({"stores": {"magnit": "992301"}}):
            assert not current_location().store_for("metro")
        assert current_location().store_for("metro") == "10"
    for bad in ("private street, 99", {"address": "private street, 99"}, {"lat": 1.2345678}):
        with pytest.raises(ToolError) as exc:
            with grocery_location(bad):
                pytest.fail("invalid location reached the query body")
        assert json.loads(str(exc.value))["error"] == "bad_request"
        assert "private" not in str(exc.value) and "1.2345678" not in str(exc.value)
    assert current_location().origin == "connector"


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence", "R-OFFLINE")
@pytest.mark.parametrize(
    ("source", "location"),
    [
        *((source, "R1") for source in ("av", "dixy", "perekrestok", "pyaterochka", "vkusvill")),
        ("magnit", {"lat": 1, "lon": 2}),
        ("globus", "R1"),
        ("lenta", {"stores": {"metro": 10}}),
        ("auchan", {"region": "R2", "stores": {"auchan": 3}}),
        ("metro", "R2"),
        ("lavka", {"region": "R2", "lat": 1, "lon": 2}),
        ("yandex_eda", "R2"),
    ],
)
async def test_unsupported_target_never_calls_an_unrelated_default(monkeypatch, source, location):
    from compare_connector.grocery_location import grocery_location, location_evidence

    async def forbidden(**kwargs):
        pytest.fail("an unsupported geographic selection dispatched a native query")

    monkeypatch.setattr(server.SOURCES[source], f"{source}_search", forbidden)
    with grocery_location(location):
        outcome, batch = await server._run_source(source, "молоко", 1)
        assert not batch and outcome.status != "ok" and not outcome.observed_at
        assert "location" in outcome.detail
        evidence = location_evidence(source, batch, outcome)
        assert evidence.status in ("unresolved", "mismatch") and not evidence.store_keys
        assert evidence.delivery_available is None and evidence.origin == "request"
        assert location_evidence("dns", []) is None


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
async def test_existing_store_arguments_reach_correct_boundaries_without_mutating_settings(monkeypatch):
    from compare_connector.grocery_location import grocery_location, location_evidence

    seen = {}
    requested = {"auchan": 3, "metro": 10, "magnit": "992301", "globus": 5011}
    settings = {"auchan": {"merchant_id": 7}, "metro": {"store_id": 11}, "magnit": {"store_code": "992302"}}
    for name, update in settings.items():
        native = server.SOURCES[name]
        monkeypatch.setattr(native, "_settings", native._settings.model_copy(update=update))

    async def auchan(method, url, label, **kwargs):
        seen["auchan"] = url
        return _capture("auchan", "search_milk_live.json")

    async def metro(label, **kwargs):
        seen["metro"] = kwargs["variables"]["storeId"]
        return _capture("metro", "search_milk_live.json")

    async def magnit(query, **kwargs):
        seen["magnit"] = kwargs["store_code"]
        return _capture("magnit")

    async def globus(url, **kwargs):
        return _fixture("globus", "search_milk_live.html").read_text(encoding="utf-8")

    monkeypatch.setattr(server.SOURCES["auchan"], "_fetch_json", auchan)
    monkeypatch.setattr(server.SOURCES["metro"], "_post_graphql", metro)
    monkeypatch.setattr(server.SOURCES["magnit"], "_fetch_search_json", magnit)
    monkeypatch.setattr(server.SOURCES["globus"], "_fetch_page_html", globus)
    monkeypatch.setattr(server.SOURCES["globus"], "_cache", TTLCache(ttl_s=60))
    with grocery_location({"stores": requested}):
        for source, key in {**requested, "auchan": 18}.items():
            outcome, batch = await server._run_source(source, "молоко", 1)
            assert outcome.status == "ok" and batch[0].store_key == str(key)
            assert location_evidence(source, batch).delivery_available is None
    assert "merchantId=3&" in seen["auchan"] and seen["metro"] == 10 and seen["magnit"] == "992301"
    for name, update in settings.items():
        assert all(getattr(server.SOURCES[name]._settings, k) == v for k, v in update.items())
    with grocery_location({"stores": {"globus": 5012}}):
        outcome, batch = await server._run_source("globus", "молоко", 1)
        assert outcome.status != "ok" and not batch
        assert location_evidence("globus", batch).status == "mismatch"


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("source", ["yandex_eda", "lavka"])
async def test_adjacent_coordinates_do_not_share_a_rounded_cache_entry(monkeypatch, source, caplog):
    from compare_connector.grocery_location import grocery_location, location_evidence

    native = server.SOURCES[source]
    seen = []

    async def replay(url, label, body):
        if source == "yandex_eda":
            location = body["location"]
            seen.append((location["latitude"], location["longitude"]))
        else:
            lon, lat = body["position"]["location"]
            seen.append((lat, lon))
        return _capture(source)

    monkeypatch.setattr(native, "_post_json", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))
    for lat in (1.234541, 1.234542, 1.234541):
        with grocery_location({"lat": lat, "lon": -2.345678}):
            outcome, offers = await server._run_source(source, "молоко", 4)
            assert outcome.status == "ok" and offers
            evidence = location_evidence(source, offers)
            assert evidence.delivery_available is None and evidence.origin == "request"
            visible = evidence.model_dump_json() + outcome.model_dump_json() + caplog.text
            assert "1.23454" not in visible and "2.345678" not in visible
            if source == "lavka":
                assert not evidence.store_keys and not any(o.store_key for o in offers)
                assert evidence.status == "selected" and "213" in evidence.reason
            else:
                assert {o.store_key for o in offers} == {"perekryostok_dn3hm", "pyaterochka_qygwe"}
                assert all(o.product_id.startswith(o.store_key + "/") for o in offers)
    assert seen == [(1.234541, -2.345678), (1.234542, -2.345678)]


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices", "R-NO-FABRICATION")
async def test_eda_strict_ranking_requires_item_stock(monkeypatch):
    native = server.SOURCES["yandex_eda"]
    payload = _capture("yandex_eda")
    del payload["blocks"][0]["payload"][0]["items"][0]["in_stock"]

    async def replay(url, label, body):
        return payload

    monkeypatch.setenv("MARKETPLACE_SOURCES", "yandex_eda")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.setattr(native, "_post_json", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))

    normal = await server.compare_prices("молоко", sources=["yandex_eda"], per_source_limit=2)
    strict = await server.compare_prices("молоко", sources=["yandex_eda"], per_source_limit=2, in_stock_only=True)
    assert normal.cheapest.price_rub == 125
    assert strict.cheapest.price_rub == 208
    assert normal.cheapest.in_stock is None and strict.cheapest.in_stock is True


def _mock_eda_http(monkeypatch, handler):
    native = server.SOURCES["yandex_eda"]

    def offline(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs["headers"])

    monkeypatch.setattr(native, "build_client", offline)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=0))


@pytest.mark.req("R-GROCERY-LOCATION.privacy", "R-DIAGNOSTIC-REDACTION")
async def test_coordinate_errors_do_not_repeat_upstream_body(monkeypatch, caplog):
    def rejection(request):
        return httpx.Response(400, text="private street, 99: 1.234541")

    _mock_eda_http(monkeypatch, rejection)
    outcome, _ = await server._run_source("yandex_eda", "молоко", 1)
    assert outcome.error_code == "transport_down" and "400" in outcome.detail
    assert "private street" not in outcome.detail + caplog.text and "1.234541" not in outcome.detail + caplog.text


@pytest.mark.req("R-GROCERY-LOCATION.privacy", "R-DIAGNOSTIC-REDACTION")
@pytest.mark.parametrize("source", ["yandex_eda", "lavka"])
async def test_unexpected_search_errors_do_not_log_or_echo_a_destination(monkeypatch, caplog, source):
    native = server.SOURCES[source]

    async def fail(url, label, body):
        raise RuntimeError("invalid destination: private street, 99: 1.234541")

    monkeypatch.setattr(native, "_post_json", fail)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=0))
    outcome, _ = await server._run_source(source, "молоко", 1)
    assert outcome.error_code == "transport_down"
    assert "private street" not in outcome.detail + caplog.text and "1.234541" not in outcome.detail + caplog.text


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy")
async def test_eda_place_search_uses_same_point_in_header_and_body(monkeypatch):
    from compare_connector.grocery_location import grocery_location

    seen = []

    def rejection(request):
        seen.append((str(request.url), request.headers["x-ya-coordinates"], json.loads(request.content)))
        return httpx.Response(404)

    _mock_eda_http(monkeypatch, rejection)
    place = "perekryostok_dn3hm"
    with grocery_location({"lat": 1.234541, "lon": -2.345678, "stores": {"yandex_eda": place}}):
        outcome, _ = await server._run_source("yandex_eda", "молоко", 1)
    assert outcome.error_code == "not_found" and "1.234541" not in outcome.model_dump_json()
    assert seen == [
        (
            server.SOURCES["yandex_eda"].PLACE_SEARCH_URL,
            "latitude=1.234541,longitude=-2.345678",
            {"text": "молоко", "place_slug": place, "location": {"lat": 1.234541, "lon": -2.345678}},
        )
    ]


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-GROCERY-LOCATION.routing", "R-COMPARE-BASKET.store")
async def test_basket_summary_unions_points_but_never_promotes_delivery_or_a_failed_line(monkeypatch):
    from compare_connector.grocery_location import basket_locations, grocery_location, location_evidence

    native = server.SOURCES["yandex_eda"]
    recorded = []

    async def replay(url, label, body):
        recorded.append(body["location"])
        return _capture("yandex_eda", {"молоко": "search_milk.json", "яблоки": "search_apples.json"}[body["text"]])

    monkeypatch.setattr(native, "_post_json", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=0))
    with grocery_location({"lat": 1, "lon": 2}):
        outcomes = await asyncio.gather(*(server._run_source("yandex_eda", q, 4) for q in ("молоко", "яблоки")))
        rows = [out.model_copy(update={"location": location_evidence(out.source, batch)}) for out, batch in outcomes]
        all_rows = basket_locations(iter(rows))["yandex_eda"]
        assert set(all_rows.store_keys) == {"perekryostok_dn3hm", "pyaterochka_pocwr", "pyaterochka_qygwe"}
        assert all_rows.delivery_available is None
        failed = server.SourceOutcome(source="yandex_eda", status="timeout")
        partial = basket_locations([rows[0], failed])["yandex_eda"]
        assert partial.status == "partial" and partial.delivery_available is None
    assert recorded == [{"latitude": 1, "longitude": 2}] * 2


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-NO-FABRICATION")
async def test_only_explicit_depot_absence_is_negative_delivery_evidence(monkeypatch):
    from compare_connector.grocery_location import grocery_location, location_evidence

    native = server.SOURCES["lavka"]
    messages = iter(["lavka_search: Lavka has no delivery depot at configured LAVKA_LAT/LAVKA_LON", "HTTP 404"])

    async def no_coverage(url, label, body):
        raise TransportDownError(next(messages), provider="lavka", status_code=404)

    monkeypatch.setattr(native, "_post_json", no_coverage)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=0))
    with grocery_location({"lat": 1, "lon": 2}):
        for expected in (False, None):
            outcome, offers = await server._run_source("lavka", "молоко", 1)
            assert outcome.error_code == "transport_down"
            assert location_evidence("lavka", offers, outcome).delivery_available is expected
