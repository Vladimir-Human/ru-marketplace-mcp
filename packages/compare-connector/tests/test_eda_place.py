"""A routed Yandex Eda request is not a returned storefront.

START_MODULE_CONTRACT
PURPOSE: Prove quote provenance through native, comparison, URL, label and saved-watch tools.
SCOPE: Synthetic store replies; use both native parsers for the Eda and Metro URL comparison.
DEPENDS: compare_connector.server, url_compare, grocery_tools, watch_scan, FastMCP, mcp_core.cache, pytest.
LINKS: M-YANDEX-EDA-PARSER; M-COMPARE; M-COMPARE-FRESHNESS; M-GROCERY-ADVISOR; M-URL-COMPARE;
       M-COMPARE-GROCERY-LOCATION; M-WATCH-SCAN; R-GROCERY-WATCH.identity; R-GROCERY-WATCH.transitions;
       R-YANDEX-EDA-CONNECTOR.hosts-and-identity; R-GROCERY-LOCATION.evidence; R-OFFER-FRESHNESS.verification;
       R-GROCERY-ADVISOR.evidence; R-OFFER-FRESHNESS.policy; R-GROCERY-LOCATION.routing; R-COMPARE-FROM-URL; R-ERRORS.
KEYWORDS: menu route, shop slug, price crossing.
END_MODULE_CONTRACT
START_MODULE_MAP
  _shop: Vary only the response place; the request, product, price and stock stay fixed.
  test_eda_url_*: Reject conflicting links before reads and require a confirmed store for savings.
  test_eda_watch_*: Scan a saved fixed-pack watch at a requested branch through a price crossing and replay.
  test_*: Require independent place evidence without losing routed retrieval or search observations.
END_MODULE_MAP
"""

import json

import pytest
from compare_connector import server
from compare_connector.grocery_tools import register_grocery_tools
from compare_connector.models_output import CompareResponse
from compare_connector.url_compare import UrlCompareResponse
from compare_connector.watch_scan import compare_watchlist_scan
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache

from .test_url_freshness import _offer

SOURCE = "yandex_eda"
STORE = "branch_a"
PID = "12345678-abcd-1234-abcd-123456789abc"
HANDLE = f"{STORE}/{PID}"
LOCATION = {"stores": {SOURCE: STORE}}
VERIFY = {"freshness": {"verify_before_recommendation": True}}


def _shop(monkeypatch, returned):
    shop = server.SOURCES[SOURCE]
    item = {"public_id": PID, "name": "Молоко", "price": 120, "available": True, "inStock": 3}
    place = {} if returned is None else {"slug": returned}
    descriptions = [{"title": "Состав", "text": "Молоко"}, {"title": "Срок годности", "text": "7 суток"}]

    async def search(url, label, body):
        if url == shop.PLACE_SEARCH_URL:
            assert body["place_slug"] == STORE
            return {"place": place, "blocks": [{"payload": {"products": [item]}}]}
        branch = {"business": "shop", "slug": STORE, "items": [{**item, "in_stock": 3}]}
        return {"header": {}, "blocks": [{"type": "places", "payload": [branch]}]}

    async def card(place_slug, product_public_id, ctx):
        assert (place_slug, product_public_id) == (STORE, PID)
        return {
            "place": place,
            "menu_item": item,
            "detailed_data": [{"payload": {"product_descriptions": descriptions}}],
        }

    monkeypatch.setenv("MARKETPLACE_SOURCES", SOURCE)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(shop, "_post_json", search)
    monkeypatch.setattr(shop, "_cdp_fetch_card", card)
    return shop


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity", "R-GROCERY-LOCATION.evidence", "R-TOOL-SCHEMA")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_routing_survives_without_a_returned_store(monkeypatch, returned):
    shop = _shop(monkeypatch, returned)
    for tier in ("cdp_fetch", "cache"):
        page = await shop.yandex_eda_search("молоко", place_slug=STORE)
        card = await shop.yandex_eda_card(page.items[0].card_handle)
        assert page.place_slug == page.items[0].place_slug == card.place_slug == STORE
        assert page.items[0].card_handle == HANDLE and card.product_id == PID
        assert card.tier_used == tier and card.price_rub == page.items[0].price_rub == 120
        assert card.url.endswith(f"?placeSlug={STORE}")
        for answer in (card, page):
            assert answer.meta.healthy and "quoted_place_slug" not in answer.model_dump_json()
            assert any(w.startswith("info:place_unconfirmed:") for w in answer.meta.warnings) is (returned is None)


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_menu_selector_does_not_establish_the_priced_store(monkeypatch, returned):
    _shop(monkeypatch, returned)
    result = await server.compare_prices("молоко", sources=[SOURCE], options={"location": LOCATION})
    (report,) = result.source_outcomes
    assert report.location.selected_id == STORE
    assert report.location.store_keys == ([STORE] if returned else [])
    if returned:
        assert result.cheapest.store_key == STORE
    else:
        assert report.location.reason == "store_unreported" and report.location.status == "unresolved"
        assert not result.offers and result.cheapest is None


@pytest.mark.req("R-GROCERY-LOCATION.evidence")
async def test_eda_menu_route_cannot_replace_missing_quote_metadata(monkeypatch):
    shop = _shop(monkeypatch, None)
    native_search = shop.yandex_eda_search

    async def public_reply(**kwargs):
        page = await native_search(**kwargs)
        # The public model retains the requested route but excludes the private per-row quote.
        return type(page).model_validate(page.model_dump())

    monkeypatch.setattr(shop, "yandex_eda_search", public_reply)
    result = await server.compare_prices("молоко", sources=[SOURCE], options={"location": LOCATION})
    (report,) = result.source_outcomes
    assert report.location.selected_id == STORE
    assert report.location.status == "unresolved" and not report.location.store_keys
    assert not result.offers and result.cheapest is None


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity", "R-GROCERY-LOCATION.evidence")
async def test_eda_conflicting_place_is_not_an_unreported_place(monkeypatch):
    shop = _shop(monkeypatch, "branch_b")
    with pytest.raises(ToolError, match="parser_drift"):
        await shop.yandex_eda_card(HANDLE)
    with pytest.raises(ToolError, match="parser_drift"):
        await shop.yandex_eda_search("молоко", place_slug=STORE)
    assert not len(shop._cache)


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.transitions")
@pytest.mark.parametrize("returned", [STORE, None, "branch_b"])
async def test_eda_watch_crosses_once_only_at_the_returned_place(tmp_path, monkeypatch, returned):
    shop = server.SOURCES[SOURCE]
    monkeypatch.setenv("MARKETPLACE_PRICE_HISTORY_DB", str(tmp_path / "watch.db"))
    monkeypatch.setenv("MARKETPLACE_SOURCES", SOURCE)
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for name in ("MCP_PRICE_HISTORY_DB", "COMPARE_GROCERY_ZONES", "COMPARE_EUR_RUB_RATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))
    saved = server.compare_watchlist(action="add", query="молоко", sources=[SOURCE], target_price_rub=100)
    assert saved.ok and saved.watch
    options = {"location": LOCATION, "store_key": STORE, "product_id": HANDLE}

    async def scan(slug, price):
        async def menu(url, label, body):
            assert url == shop.PLACE_SEARCH_URL and body["place_slug"] == STORE
            item = {"public_id": PID, "name": "Молоко 1 л", "price": price, "available": True, "inStock": 3}
            place = {} if slug is None else {"slug": slug}
            return {"place": place, "blocks": [{"payload": {"products": [item]}}]}

        monkeypatch.setattr(shop, "_post_json", menu)
        return await compare_watchlist_scan(watch_id=saved.watch.watch_id, options=options)

    above = await scan(STORE, 120)
    assert above.complete and above.checks[0].matched == 1 and not above.events
    below = await scan(returned, 90)
    if returned != STORE:
        assert not below.complete and not below.events and below.checks[0].matched == 0
        return
    assert below.complete
    hits = [e for e in below.events if e.event_type == "target_price_reached"]
    assert [(e.store_key, e.product_id, e.previous_price_rub, e.current_price_rub) for e in hits] == [
        (STORE, HANDLE, 120, 90)
    ]
    repeat = await scan(STORE, 90)
    assert repeat.complete and not repeat.events


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_freshness_needs_the_card_to_repeat_the_listing_place(monkeypatch, returned):
    _shop(monkeypatch, returned)
    result = await server.compare_prices("молоко", sources=[SOURCE], in_stock_only=True, options=VERIFY)
    (offer,) = result.offers
    assert (offer.product_id, offer.store_key, offer.price_rub, offer.in_stock) == (HANDLE, STORE, 120, True)
    evidence = offer.freshness
    assert evidence.verification_status == ("card_verified" if returned else "verification_failed")
    assert evidence.identity_verified is False  # No manufacturer identifiers in either reply.
    assert evidence.price_verified is evidence.stock_verified is bool(returned)
    assert result.cheapest == result.cheapest_comparable == (offer if returned else None)


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_standalone_price_check_cannot_match_a_routing_slug(monkeypatch, returned):
    _shop(monkeypatch, returned)
    response = await server.compare_verify_offer(SOURCE, HANDLE, 120)
    assert response["card"]["price_rub"] == 120
    assert response["price_verification"]["matches"] is (True if returned else None)
    if not returned:
        assert (
            response["price_verification"]["observed_price_rub"] is response["price_verification"]["delta_rub"] is None
        )


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_explicit_location_requires_a_returned_place(monkeypatch, returned):
    _shop(monkeypatch, returned)
    if returned:
        checked = await server.compare_verify_offer(SOURCE, HANDLE, 120, location=LOCATION)
        assert checked["price_verification"]["matches"] is True
    else:
        with pytest.raises(ToolError, match="location unconfirmed"):
            await server.compare_verify_offer(SOURCE, HANDLE, 120, location=LOCATION)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-FROM-URL.canonical-and-compare")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_url_savings_need_a_confirmed_source_place(monkeypatch, returned):
    _shop(monkeypatch, returned)

    async def alternatives(**kwargs):
        row = _offer(90, verified=True).model_copy(update={"title": kwargs["query"]})
        return CompareResponse(query=kwargs["query"], offers=[row])

    monkeypatch.setattr(server, "compare_prices", alternatives)
    url = f"https://eda.yandex.ru/retail/market/product/{PID}?placeSlug={STORE}"
    result = await server.compare_from_url(url, sources=["lenta"], options=VERIFY)
    assert result.source_price_rub == 120 and result.best_alternative.price_rub == 90
    assert result.savings_rub == (30 if returned else None)
    assert bool(result.cheaper_comparable_offers) is bool(returned)


@pytest.mark.req(
    "R-COMPARE-FROM-URL.canonical-and-compare", "R-GROCERY-LOCATION.routing", "R-OFFER-FRESHNESS.policy", "R-ERRORS"
)
@pytest.mark.parametrize("query", ["placeSlug=branch_b", "place_slug=branch%5Fb"])
@pytest.mark.parametrize("reported", [True, False])
async def test_eda_url_cannot_override_a_selected_store(monkeypatch, query, reported):
    shop, metro = server.SOURCES[SOURCE], server.SOURCES["metro"]
    calls = []

    async def card(place_slug, product_public_id, ctx):
        calls.append((SOURCE, place_slug))
        item = {"public_id": PID, "name": "Milk", "price": 120, "available": True, "inStock": 3}
        return {"place": {"slug": place_slug} if reported else {}, "menu_item": item}

    async def search(method, url, *, json_body):
        calls.append(("metro", json_body["variables"]["storeId"]))
        stock = {"store_id": 10, "value": 3, "prices": {"price": 90}}
        row = {"id": 1, "name": "Milk", "slug": "milk", "stocks": [stock]}
        return 200, json.dumps({"data": {"search": {"products": {"products": [row], "total": 1}}}})

    monkeypatch.setenv("MARKETPLACE_SOURCES", "yandex_eda,metro")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.delenv("COMPARE_GROCERY_ZONES", raising=False)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(metro, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(shop, "_cdp_fetch_card", card)
    monkeypatch.setattr(metro, "_request_raw", search)
    url = f"https://eda.yandex.ru/retail/market/product/{PID}"
    options = {"location": {"stores": {SOURCE: STORE, "metro": 10}}, "freshness": {"require_fresh": True}}
    args = {"sources": ["metro"], "options": options}
    async with Client(server.mcp) as client:
        rejected = await client.call_tool("compare_from_url", {**args, "url": f"{url}?{query}"}, raise_on_error=False)
        assert not calls
        assert rejected.is_error and rejected.structured_content is None
        error = json.loads(rejected.content[0].text)
        assert error["error"] == "bad_request" and error["retryable"] is False
        assert STORE not in rejected.content[0].text and "branch_b" not in rejected.content[0].text

        accepted = await client.call_tool("compare_from_url", {**args, "url": f"{url}?placeSlug={STORE}"})
    result = UrlCompareResponse.model_validate(accepted.structured_content)
    assert calls == [(SOURCE, STORE), ("metro", 10)]
    assert result.source_price_rub == 120 and result.best_alternative.price_rub == 90
    assert result.best_alternative.store_key == "10"
    assert (result.savings_rub, result.savings_pct) == ((30, 25) if reported else (None, None))
    assert result.cheaper_comparable_offers == ([result.best_alternative] if reported else [])


@pytest.mark.req("R-GROCERY-ADVISOR.evidence", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("returned", [None, STORE])
async def test_eda_advisor_retains_labels_but_only_prices_at_the_returned_place(monkeypatch, returned):
    _shop(monkeypatch, returned)
    monkeypatch.setenv("MARKETPLACE_GROCERY_TOOLS", "1")
    app = FastMCP("eda-place")
    register_grocery_tools(app, server)
    async with Client(app) as client:
        result = await client.call_tool(
            "compare_grocery_advisor", {"query": "молоко", "options": {"sources": [SOURCE]}}
        )
    answer = result.structured_content
    (label,) = answer["products"]
    assert label["facts"]["ingredients"] == "Молоко"
    assert (label["price_rub"], label["in_stock"]) == ((120, True) if returned else (None, None))
    assert answer["best_budget"] == (label["ref"] if returned else None)
