"""A routed Yandex Eda request is not a returned storefront.

START_MODULE_CONTRACT
PURPOSE: Prove quote provenance through native, comparison, URL and label tools.
SCOPE: One synthetic retail listing and product; replace only store I/O and the unrelated URL alternative.
DEPENDS: compare_connector.server, grocery_tools, FastMCP, mcp_core.cache, pytest.
LINKS: M-YANDEX-EDA-PARSER; M-COMPARE; M-COMPARE-FRESHNESS; M-GROCERY-ADVISOR; M-URL-COMPARE;
       R-YANDEX-EDA-CONNECTOR.hosts-and-identity; R-GROCERY-LOCATION.evidence; R-OFFER-FRESHNESS.verification;
       R-GROCERY-ADVISOR.evidence; R-OFFER-FRESHNESS.policy.
END_MODULE_CONTRACT
START_MODULE_MAP
  _shop: Vary only the response place; the request, product, price and stock stay fixed.
  test_*: Require independent place evidence without losing routed retrieval or search observations.
END_MODULE_MAP
"""

import pytest
from compare_connector import server
from compare_connector.grocery_tools import register_grocery_tools
from compare_connector.models_output import CompareResponse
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


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity", "R-GROCERY-LOCATION.evidence")
async def test_eda_conflicting_place_is_not_an_unreported_place(monkeypatch):
    shop = _shop(monkeypatch, "branch_b")
    with pytest.raises(ToolError, match="parser_drift"):
        await shop.yandex_eda_card(HANDLE)
    with pytest.raises(ToolError, match="parser_drift"):
        await shop.yandex_eda_search("молоко", place_slug=STORE)
    assert not len(shop._cache)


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
