"""Card lookup must stay on the requested point, without disclosing it.

START_MODULE_CONTRACT
PURPOSE: Match the query and verification scopes, including exact coordinates and quoted stock nodes.
SCOPE: Public grocery fixtures through native tools, with only network boundaries replaced.
DEPENDS: compare_connector.server, compare_connector.grocery_location, mcp_core.cache, pytest.
LINKS: R-GROCERY-LOCATION.routing, R-GROCERY-LOCATION.privacy, R-GROCERY-LOCATION.evidence, R-OFFER-FRESHNESS.policy.
END_MODULE_CONTRACT
"""

import json
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.grocery_location import grocery_location
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache

from .test_image_url import _fixture


@pytest.mark.req("R-GROCERY-LOCATION.routing")
@pytest.mark.parametrize(
    ("source", "key", "value"),
    [("metro", "store_id", 42), ("magnit", "store_code", "998876"), ("auchan", "merchant_id", 8)],
)
async def test_card_dispatch_stays_at_target_and_default_is_unmodified(monkeypatch, source, key, value):
    calls = []

    async def card(**kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setitem(server.SOURCES, source, SimpleNamespace(**{f"{source}_card": card}))
    with grocery_location({"stores": {source: value}}):
        await server._call_card_tool(source, "1234")
    await server._call_card_tool(source, "1234")
    assert calls[0] == {**calls[1], key: value}
    assert key not in calls[1]


_HANDLES = {
    "lavka": "moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre",
    "yandex_eda": "perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba",
}


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("source", _HANDLES)
async def test_card_receives_exact_point_and_neighbouring_points_do_not_share_cache(monkeypatch, caplog, source):
    native = server.SOURCES[source]
    text = _fixture(source, "card_milk.json").read_text(encoding="utf-8")
    seen = []

    async def post(url, label, body):
        lon, lat = body["position"]["location"]
        seen.append((lat, lon))
        return json.loads(text)

    build = getattr(native.parser, "build_card_fetch_js", None)

    def record(*args, **kwargs):
        seen.append((kwargs["lat"], kwargs["lon"]))
        return build(*args, **kwargs)

    async def render(*args, **kwargs):
        return {
            "ok": True,
            "status": 200,
            "content_type": "application/json",
            "text": text,
            "bytes": len(text.encode()),
            "page_url": "https://eda.yandex.ru/moscow/retail",
        }

    if source == "lavka":
        monkeypatch.setattr(native, "_post_json", post)
    else:
        monkeypatch.setattr(native.parser, "build_card_fetch_js", record)
        monkeypatch.setattr(native, "_cdp_render", render)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=90))
    for lat in (1.234541, 1.234542, 1.234541):
        with grocery_location({"lat": lat, "lon": -2.345678}):
            card, _ = await server._call_card_tool(source, _HANDLES[source])
            assert card["meta"]["healthy"] and card["price_rub"] > 0
            assert "1.23454" not in json.dumps(card) + caplog.text
    assert seen == [(1.234541, -2.345678), (1.234542, -2.345678)]


@pytest.mark.req("R-GROCERY-LOCATION.privacy", "R-DIAGNOSTIC-REDACTION")
@pytest.mark.parametrize("source", _HANDLES)
async def test_card_transport_error_never_echoes_location(monkeypatch, caplog, source):
    native = server.SOURCES[source]

    async def failed(*args, **kwargs):
        raise RuntimeError("invalid destination private street: 1.234541")

    monkeypatch.setattr(native, "_post_json" if source == "lavka" else "_cdp_render", failed)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=0))
    with grocery_location({"lat": 1.234541, "lon": -2.345678}), pytest.raises(ToolError) as exc:
        await server._call_card_tool(source, _HANDLES[source])
    assert "1.23454" not in caplog.text + str(exc.value)
    assert "private street" not in caplog.text + str(exc.value)


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.policy")
async def test_targeted_uncached_catalog_records_an_actual_load(monkeypatch):
    native = server.SOURCES["lenta"]
    payload = _fixture("lenta", "search_milk.json").read_text(encoding="utf-8")

    async def replay(*args, **kwargs):
        return 200, payload, "R2"

    monkeypatch.setattr(native, "_cdp_api_call", replay)
    monkeypatch.setattr(native, "_cache", TTLCache(ttl_s=60))
    options = {"location": {"region": "r2", "stores": {"lenta": 124}}, "freshness": {"require_fresh": True}}
    result = await server.compare_prices("молоко", sources=["lenta"], options=options)
    assert result.offers and result.cheapest_comparable is not None
    for row in result.offers:
        assert row.freshness.cache_hit is False and row.freshness.fetched_at is not None
        assert row.freshness.stock_status == "fresh" and row.freshness.source_observed_at is None
        if row.price_rub is None:
            assert row.in_stock is False and row.freshness.status == "unknown"
        else:
            assert row.freshness.status == "fresh" and row.freshness.price_status == "fresh"
    assert [row.price_rub for row in result.offers] == [131.59, 284.29, None]
    assert len(native._cache) == 0


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification", "R-TOOL-SCHEMA")
@pytest.mark.parametrize(
    ("source", "handle", "fixture", "method", "key", "value"),
    [
        ("metro", "116033", "card_milk_tiers_live.json", "_post_graphql", "quoted_store_id", 10),
        ("magnit", "8000008410", "card_coffee_regular.json", "_fetch_card_json", "quoted_store_code", "992301"),
        (
            "auchan",
            "moloko-m-ultrapasterizovannoe-3-2-950-g",
            "card_milk_live.json",
            "_fetch_json",
            "quoted_store_id",
            1,
        ),
    ],
)
async def test_label_check_sees_quoted_node_while_public_contract_stays_unchanged(
    monkeypatch, source, handle, fixture, method, key, value
):
    native = server.SOURCES[source]
    raw = _fixture(source, fixture).read_text(encoding="utf-8")

    async def fetched(*args, **kwargs):
        return json.loads(raw)

    monkeypatch.setattr(native, method, fetched)
    public, _ = await server._call_card_tool(source, handle)
    assert key not in public
    internal, _ = await server._call_grocery_card(source, handle)
    assert internal.pop(key) == value
    assert internal == public


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification", "R-FIXTURES")
@pytest.mark.parametrize("stock", [18, 1, None])
async def test_auchan_recheck_uses_only_the_exact_quoted_stock_node(monkeypatch, stock):
    from compare_connector.freshness import FreshnessPolicy, apply_freshness_policy
    from compare_connector.models_output import MarketOffer

    raw = json.loads(_fixture("auchan", "card_milk_live.json").read_text(encoding="utf-8"))
    raw["stock"]["storeId"] = stock  # Price and SKU stay identical, only fulfillment evidence changes.
    calls = []

    async def fetch(method, url, *args, **kwargs):
        calls.append(url)
        return raw

    monkeypatch.setattr(server.SOURCES["auchan"], "_fetch_json", fetch)
    row = MarketOffer(
        source="auchan", product_id=raw["code"], store_key="18", price_rub=119.99, in_stock=True, title=raw["title"]
    )
    with grocery_location({"stores": {"auchan": 7}}):
        (checked,) = await apply_freshness_policy(
            [row], FreshnessPolicy(verify_before_recommendation=True), verify_offer=server.compare_verify_offer
        )
    assert len(calls) == 1 and "merchantId=7" in calls[0]
    assert checked.freshness.price_verified is (stock == 18)
    assert checked.freshness.stock_verified is (stock == 18)
