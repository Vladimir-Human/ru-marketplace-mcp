"""Final basket eligibility over complete, dated line evidence; no real transport or time delays."""

# START_MODULE_CONTRACT
# PURPOSE: Keep earlier prices and card checks from outliving the requested age or defeating comparability.
# SCOPE: In-process MCP basket calls; simulated listing, card and UTC clock; history disabled.
# DEPENDS: compare_connector.basket, freshness, grocery_pricing, models_output, server; Magnit server and models; mcp_core.cache; FastMCP, pytest, datetime.
# LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.freshness; R-OFFER-FRESHNESS.policy; R-COMPARE-COMPARABLE-OUTLIER.
#        R-COMPARE-BASKET.lines; R-OFFER-FRESHNESS.verification; R-COMPARE-CHECKOUT.basket; R-GROCERY-PRICING.offer.
#        M-MAGNIT-PARSER; R-MAGNIT-CONNECTOR.weighted.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Check age boundaries, eligible replacements, full-pool price floors and unit-family selection.
# test_card_shortlist_*: Contrast bounded whole-line card checks with a single sticker-price comparison.
# _verified_stock: Exercise strict card stock with multiple packs and aliases at independent branches.
# test_magnit_basket_card_must_confirm_the_priced_shelf_step: Distinguish a per-step quote from its numeric price.
# test_magnit_verification_requires_native_steps_on_both_sides: Exercise the real search and card parsers with only transport replaced.
# _listing_limit: Separate the known listing ceiling from a card confirming only availability.
# END_MODULE_MAP

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import basket, freshness, server
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms
from fastmcp import Client
from magnit_connector.models_output import MagnitCardResponse, MagnitProduct, MagnitSearchResponse

_START = datetime(2026, 10, 1, 12, tzinfo=UTC)
_QUERIES = ["молоко", "чай"]


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        instant = _START

        @classmethod
        def now(cls, tz):
            assert tz == UTC
            return cls.instant

    monkeypatch.setattr(freshness, "datetime", Clock)
    monkeypatch.setattr(basket, "datetime", Clock, raising=False)
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,compare")
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    return Clock


def _row(title, price, *, age=0, store="5011", volume_ml=None):
    return MarketOffer(
        source="globus",
        store_key=store,
        product_id=str(price),
        title=title,
        price_rub=price,
        in_stock=True,
        sale_terms=SaleTerms(available=10, volume_ml=volume_ml),
        freshness=OfferFreshness(fetched_at=_START - timedelta(seconds=age)),
    )


async def _compare(monkeypatch, search, *, lines=False, card=None, options=None, sort_by="price", unit="package"):
    monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    items = [{"query": q, "quantity": 1, "unit": unit if q == "молоко" else "package"} for q in _QUERIES]
    args = {
        "items": items if lines else _QUERIES,
        "sources": ["globus"],
        "in_stock_only": True,
        "eur_rub_rate": 100,
        "sort_by": sort_by,
        "options": options,
    }
    async with Client(server.mcp) as client:
        return (await client.call_tool("compare_basket", args)).structured_content


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-BASKET.freshness", "R-COMPARE-CHECKOUT.delivery")
@pytest.mark.parametrize("lines", [False, True])
@pytest.mark.parametrize("elapsed", [10, 11])
async def test_card_age_at_basket_decision_includes_later_items(monkeypatch, clock, lines, elapsed):
    calls = []

    async def search(query, limit):
        calls.append(query)
        if query == "чай":
            clock.instant += timedelta(seconds=elapsed)
        return [_row(query, 100 if query == "молоко" else 50)]

    async def card(product_id_or_url):
        calls.append(product_id_or_url)
        return {
            "product_id": product_id_or_url,
            "store_id": 5011,
            "price_rub": int(product_id_or_url),
            "in_stock": True,
            "stock_max": 10,
        }

    options = {
        "freshness": {"max_age_s": 10, "require_fresh": True, "verify_before_recommendation": True},
        "checkout": {"delivery": {"rates": [{"source": "globus", "store_key": "5011", "fee_rub": 30}]}},
    }
    data = await _compare(monkeypatch, search, lines=lines, card=card, options=options)
    assert calls == ["молоко", "100", "чай", "50"]
    first, second = data["items"]
    assert second["best_offer"]["freshness"]["stock_verified"]
    checkout = data["checkout"]
    if elapsed == 10:
        assert first["best_offer"]["freshness"]["price_verified"]
        assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 150
        assert checkout["total_rub"] == 180 and checkout["delivery"]["recommendation"] == "single"
    else:
        assert first["best_offer"] is None and not first["store_prices_rub"]
        assert data["best_single_store"] is data["best_single_store_total_rub"] is None
        assert data["single_store_totals"][0]["matched_items"] == ["чай"]
        assert not data["split_complete"] and data["split_basket_total_rub"] == 50
        assert data["split_missing_items"] == ["молоко"] and data["split_savings_rub"] is None
        assert not checkout["selected"] and checkout["total_rub"] is None
        assert "freshness_excluded" in checkout["gaps"] and checkout["delivery"]["recommendation"] is None


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-BASKET.store", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize("lines", [False, True])
async def test_aged_winner_yields_to_another_branch_without_borrowing_stock(monkeypatch, clock, lines):
    async def search(query, limit):
        if query == "молоко":
            return [_row(query, 100, age=9), _row(query, 120, store="5012")]
        clock.instant += timedelta(seconds=2)
        return [_row(query, 30), _row(query, 50, store="5012")]

    data = await _compare(monkeypatch, search, lines=lines, options={"freshness": {"max_age_s": 10}})
    assert [item["best_offer"]["store_key"] for item in data["items"]] == ["5012", "5011"]
    assert data["best_single_store_total_rub"] == 170 and data["split_basket_total_rub"] == 150
    assert data["split_savings_rub"] == 20
    full, partial = data["single_store_totals"]
    assert full["store_key"] == "5012" and full["complete_coverage"]
    assert partial["store_key"] == "5011" and partial["missing_items"] == ["молоко"]


@pytest.mark.req("R-COMPARE-BASKET.freshness", "R-COMPARE-COMPARABLE-OUTLIER", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize("lines", [False, True])
async def test_age_filter_keeps_full_pool_outlier_cut_for_both_totals(monkeypatch, clock, lines):
    async def search(query, limit):
        quotes = [(1, 0), (95, 900), (100, 0), (110, 900)] if query == "молоко" else [(50, 0)]
        return [_row(query, price, age=age) for price, age in quotes]

    legacy = await _compare(monkeypatch, search, lines=lines)
    assert legacy["best_single_store_total_rub"] == legacy["split_basket_total_rub"] == 145
    opts = {"freshness": {"require_fresh": True}, "checkout": {"profile": {}}}
    data = await _compare(monkeypatch, search, lines=lines, options=opts)
    assert data["items"][0]["best_offer"]["price_rub"] == 100
    assert data["single_store_totals"][0]["item_prices_rub"]["молоко"] == 100
    assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 150
    assert data["checkout"]["standard_goods_rub"] == data["checkout"]["personalized_goods_rub"] == 150


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-COMPARABLE-OUTLIER", "R-COMPARE-BASKET.lines")
async def test_line_floor_compares_the_requested_amount_not_a_sticker(monkeypatch, clock):
    async def search(query, limit):
        if query == "чай":
            return [_row(query, 50)]
        return [_row(query, 9, volume_ml=100), *[_row(query, p, volume_ml=1000) for p in (95, 100, 110)]]

    data = await _compare(monkeypatch, search, lines=True, unit="l", options={"freshness": {"require_fresh": True}})
    assert data["items"][0]["best_offer"]["purchase"]["sale_units"] == 10
    assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 140


@pytest.mark.req(
    "R-COMPARE-BASKET.freshness",
    "R-COMPARE-BASKET.lines",
    "R-OFFER-FRESHNESS.verification",
    "R-COMPARE-COMPARABLE-OUTLIER",
)
@pytest.mark.parametrize(
    ("packs", "limit", "basket_cards", "single_cards", "units", "total"),
    [
        # Ten small packs cost 90, not a suspicious 9 for the requested litre.
        ({9: 100, 95: 1000, 100: 1000, 110: 1000}, 5, [9, 95, 100, 110], [95, 100, 110], 10, 140),
        # A genuine outlier still loses. Two 600 ml packs cost 110; one litre pack costs 95.
        ({1: 1000, 55: 600, 95: 1000, 100: 1000, 110: 1000}, 1, [95], [55], 1, 145),
    ],
)
async def test_card_shortlist_prices_the_requested_quantity_only_for_basket_lines(
    monkeypatch, clock, packs, limit, basket_cards, single_cards, units, total
):
    calls = []

    async def search(query, limit):
        if query == "чай":
            return [_row(query, 50)]
        return [_row(query, price, volume_ml=ml) for price, ml in packs.items()]

    async def card(product_id_or_url):
        price = int(product_id_or_url)
        calls.append(price)
        return {
            "product_id": product_id_or_url,
            "store_id": 5011,
            "price_rub": price,
            "volume_ml": packs.get(price),
            "in_stock": True,
            "stock_max": 10,
        }

    options = {"freshness": {"verify_before_recommendation": True, "verify_top_n": limit}}
    data = await _compare(monkeypatch, search, lines=True, unit="l", card=card, options=options)
    checked = calls.copy()
    calls.clear()
    single = await server.compare_prices(
        "молоко", sources=["globus"], in_stock_only=True, eur_rub_rate=100, options=options
    )
    assert calls == single_cards and single.cheapest_comparable.price_rub == single_cards[0]
    calls.clear()
    strings = await _compare(monkeypatch, search, card=card, options=options)
    assert calls == [*single_cards, 50]
    assert strings["items"][0]["best_offer"]["price_rub"] == single_cards[0]

    assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == total, checked
    assert checked == [*basket_cards, 50]
    milk = data["items"][0]["best_offer"]
    assert milk["price_rub"] == basket_cards[0] and milk["purchase"]["sale_units"] == units
    assert milk["freshness"]["price_verified"] and milk["freshness"]["stock_verified"]


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-UNIT-PRICE.sort-by", "R-COMPARE-BASKET.store")
async def test_stale_litres_do_not_promote_the_unranked_kilograms(monkeypatch, clock):
    async def search(query, limit):
        if query == "чай":
            return [_row("чай 100 г", 50)]
        return [_row("молоко 1 л", 90, age=900), _row("молоко 1 л", 100, age=900), _row("молоко 1 кг", 80)]

    data = await _compare(monkeypatch, search, sort_by="unit_price", options={"freshness": {"require_fresh": True}})
    assert data["items"][0]["best_offer"] is None and not data["items"][0]["store_prices_rub"]
    assert data["best_single_store_total_rub"] is None and not data["split_complete"]
    assert data["single_store_totals"][0]["matched_items"] == ["чай"]


# START_BLOCK_VERIFIED_COUNTS
async def _verified_stock(monkeypatch, *, mode, available, verify=True, stock_only=True, fallback=False):
    queries = ["молоко", "чай" if mode == "multiple" else "молоко цельное"]
    items = [
        {"query": q, "quantity": 2 if mode == "multiple" and q == "молоко" else 1, "unit": "package"} for q in queries
    ]

    async def search(query, limit):
        if query == "чай":
            return [_row(query, 50)]
        milk = _row("молоко цельное", 100)
        milk.sale_terms = SaleTerms(available=available)
        return [milk, _row(milk.title, 120, store="5012")] if fallback else [milk]

    async def card(product_id_or_url):
        price = int(product_id_or_url)
        return {
            "product_id": product_id_or_url,
            "store_id": 5012 if price == 120 else 5011,
            "price_rub": price,
            "in_stock": True,
            "stock_max": available if price == 100 else 10,
        }

    monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    args = {
        "items": queries if mode == "strings" else items,
        "sources": ["globus"],
        "in_stock_only": stock_only,
        "eur_rub_rate": 100,
        "options": {"freshness": {"verify_before_recommendation": verify, "verify_top_n": 2}},
    }
    async with Client(server.mcp) as client:
        return (await client.call_tool("compare_basket", args)).structured_content


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-BASKET.freshness", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize("mode", ["multiple", "aliases", "strings"])
@pytest.mark.parametrize("available", [None, 1, 2])
async def test_verified_stock_requires_evidence_for_every_additional_sale_unit(monkeypatch, clock, mode, available):
    data = await _verified_stock(monkeypatch, mode=mode, available=available)
    store = data["single_store_totals"][0]
    if available == 2:
        expected = 250 if mode == "multiple" else 200
        assert data["split_complete"] and store["complete_coverage"]
        assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == expected
    else:
        missing = "молоко" if mode == "multiple" else "молоко цельное"
        assert not data["split_complete"] and not store["complete_coverage"]
        assert data["best_single_store_total_rub"] is data["split_savings_rub"] is None
        assert data["split_missing_items"] == store["missing_items"] == [missing]
        assert store["total_rub"] == data["split_basket_total_rub"] == (50 if mode == "multiple" else 100)
        if mode == "aliases" and available is None:
            assert data["items"][0]["best_offer"]["purchase"]["available_sale_units"] is None


@pytest.mark.req("R-COMPARE-BASKET.freshness", "R-COMPARE-BASKET.store", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize("mode", ["aliases", "strings"])
async def test_verified_alias_can_use_independent_stock_at_another_branch(monkeypatch, clock, mode):
    data = await _verified_stock(monkeypatch, mode=mode, available=None, fallback=True)
    assert [i["best_offer"]["store_key"] for i in data["items"]] == ["5011", "5012"]
    assert data["best_single_store_total_rub"] == 240 and data["split_basket_total_rub"] == 220
    assert data["single_store_totals"][0]["store_key"] == "5012" and data["split_savings_rub"] == 20


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-COMPARE-BASKET.lines")
@pytest.mark.parametrize(("verify", "stock_only"), [(True, False), (False, True)])
async def test_no_confirmed_count_gate_without_both_stock_and_card_checks(monkeypatch, clock, verify, stock_only):
    data = await _verified_stock(monkeypatch, mode="multiple", available=None, verify=verify, stock_only=stock_only)
    assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 250
    assert any(note.startswith("stock_unknown:") for note in data["warnings"])


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    ("grams", "weighted", "status"),
    [
        (250, True, "verification_mismatch"),
        (None, True, "verification_failed"),
        (500, False, "verification_mismatch"),
        (500, True, "card_verified"),
    ],
)
async def test_magnit_basket_card_must_confirm_the_priced_shelf_step(monkeypatch, clock, grams, weighted, status):
    branch = {"store_code": "5011", "quoted_store_code": "5011", "in_stock": True, "price_kind": "regular"}
    apples = {**branch, "product_id": "12345", "title": "Яблоки", "price_rub": 100, "quantity": 2000}
    tea = {**branch, "product_id": "67890", "title": "Чай", "price_rub": 50, "quantity": 10}

    async def search(query, **kwargs):
        if query == "яблоки":
            item = MagnitProduct(**apples, is_weighted=True, weight_g=500, unit="500г")
        else:
            item = MagnitProduct(**tea)
        return MagnitSearchResponse(query=query, store_code="5011", items=[item])

    async def card(product_id_or_url, **kwargs):
        if product_id_or_url == apples["product_id"]:
            unit = f"{grams}г" if grams else "вес"
            return MagnitCardResponse(**apples, is_weighted=weighted, weight_g=grams, unit=unit if weighted else "шт")
        return MagnitCardResponse(**tea)

    shop = SimpleNamespace(magnit_search=search, magnit_card=card)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "magnit,compare")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"magnit": shop})
    args = {
        "sources": ["magnit"],
        "eur_rub_rate": 100,
        "in_stock_only": True,
        "options": {"freshness": {"verify_before_recommendation": True}},
    }
    items = [{"query": "яблоки", "quantity": 1, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    result = await server.compare_basket(items, **args)
    (store,) = result.single_store_totals
    verified = status == "card_verified"
    if verified:
        assert result.best_single_store_total_rub == result.split_basket_total_rub == 250
        purchase = result.items[0].best_offer.purchase
        assert purchase.estimated and purchase.line_total_rub == 200
        assert (purchase.sale_units, purchase.available_sale_units) == (2, 4)
    else:
        assert result.best_single_store_total_rub is None and result.items[0].best_offer is None
        assert not result.split_complete and not store.complete_coverage
        assert result.split_missing_items == store.missing_items == ["яблоки"]
        assert result.split_basket_total_rub == store.total_rub == 50

    (row,) = (await server.compare_prices("яблоки", **args)).offers
    assert (row.store_key, row.price_rub, row.sale_terms.step_kg) == ("5011", 100, 0.5)
    assert row.freshness.verification_status == status
    assert row.freshness.price_verified is row.freshness.stock_verified is verified


@pytest.mark.req("R-MAGNIT-CONNECTOR.weighted", "R-COMPARE-BASKET.lines", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    ("listed", "returned", "listing_g", "card_g"),
    [
        ({"shelfWeight": 500}, {}, 500, None),
        ({"shelfWeight": 500}, {"shelfLabel": "250г"}, 500, None),
        ({"shelfWeight": 500}, {"shelfWeight": 500, "shelfLabel": "0,25 кг"}, 500, None),
        ({"shelfWeight": 500}, {"shelfWeight": 500, "shelfLabel": "1 500 г"}, 500, None),
        ({"shelfWeight": 500}, {"shelfWeight": 500.9}, 500, None),
        ({}, {"shelfWeight": 500}, None, 500),
        ({"shelfWeight": 500.9}, {"shelfWeight": 500}, None, 500),
        ({"shelfWeight": 500, "shelfLabel": "250г"}, {"shelfWeight": 500}, None, 500),
        ({"shelfWeight": 500.0}, {"shelfWeight": "500", "shelfLabel": "0,5 кг"}, 500, 500),
    ],
)
async def test_magnit_verification_requires_native_steps_on_both_sides(
    monkeypatch, listed, returned, listing_g, card_g
):
    from magnit_connector import server as shop
    from mcp_core.cache import TTLCache

    apples = {"id": "123456", "storeCode": "5011", "name": "Яблоки", "price": 10000, "quantity": 2000}
    tea = {"id": "678901", "storeCode": "5011", "name": "Чай", "price": 5000, "quantity": 10}
    weight = {"isWeighted": True, "shelfLabel": "500г"}
    # The same table mass proves a fixed pack of tea, never the price increment for loose apples.
    table = {"type": "tableType", "parameters": [{"name": "Вес, кг", "value": "0,5"}]}

    async def request(method, url, label, *, json_body=None):
        if method == "POST":
            assert json_body["storeCode"] == "5011"
            rows = {"яблоки": {**apples, "weighted": {**weight, **listed}}, "чай": {**tea, "name": "Чай 500 г"}}
            return {"items": [rows[json_body["term"]]], "pagination": {"totalCount": 1}}
        assert method == "GET" and "/stores/5011?" in url
        row = {**apples, "weighted": {**weight, **returned}} if "/123456/" in url else tea
        return {**row, "details": [table]}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "magnit,compare")
    monkeypatch.setattr(server, "SOURCES", {"magnit": shop})
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.setattr(shop, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(shop, "_request_json", request)
    args = {
        "sources": ["magnit"],
        "eur_rub_rate": 100,
        "in_stock_only": True,
        "options": {"location": {"stores": {"magnit": "5011"}}, "freshness": {"verify_before_recommendation": True}},
    }
    verified = listing_g is not None and listing_g == card_g
    (row,) = (await server.compare_prices("яблоки", **args)).offers
    assert row.price_rub == 100 and row.sale_terms.step_kg == (listing_g / 1000 if listing_g else None)
    assert row.freshness.price_verified is row.freshness.stock_verified is verified
    items = [{"query": "яблоки", "quantity": 1, "unit": "kg"}, {"query": "чай", "quantity": 1, "unit": "package"}]
    result = await server.compare_basket(items, **args)
    assert result.best_single_store_total_rub == (250 if verified else None)
    assert result.split_basket_total_rub == (250 if verified else 50)
    native = await shop.magnit_card("123456", store_code="5011")
    assert native.weight_g == card_g and native.unit == returned.get("shelfLabel", "500г")


def _listing_limit(monkeypatch, listed):
    async def search(query, limit):
        if query == "чай":
            return [_row(query, 50)]
        milk = _row("молоко цельное", 100)
        milk.sale_terms = SaleTerms(available=listed)
        return [milk]

    async def card(product_id_or_url):
        return {
            "product_id": product_id_or_url,
            "store_id": 5011,
            "price_rub": int(product_id_or_url),
            "in_stock": True,
            "stock_max": None if product_id_or_url == "100" else 10,
        }

    monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})


@pytest.mark.req("R-COMPARE-BASKET.freshness", "R-COMPARE-BASKET.lines", "R-COMPARE-CHECKOUT.basket")
@pytest.mark.parametrize(
    ("mode", "listed", "strict", "total"),
    [
        ("multiple", 1, False, 50),
        ("aliases", 1, False, 100),
        ("strings", 1, False, 100),
        ("multiple", 2, False, 250),
        ("multiple", 2, True, 50),
    ],
)
async def test_listing_limit_is_a_ceiling_not_card_count_proof(monkeypatch, clock, mode, listed, strict, total):
    _listing_limit(monkeypatch, listed)
    queries = ["молоко", "чай" if mode == "multiple" else "молоко цельное"]
    items = [
        {"query": q, "quantity": 2 if mode == "multiple" and q == "молоко" else 1, "unit": "package"} for q in queries
    ]
    options = {"freshness": {"verify_before_recommendation": True, "verify_top_n": 2}}
    if listed == 2 or mode != "multiple":
        options["checkout"] = {"profile": {}}
    result = await server.compare_basket(
        queries if mode == "strings" else items,
        sources=["globus"],
        in_stock_only=strict,
        eur_rub_rate=100,
        options=options,
    )
    (store,) = result.single_store_totals
    assert result.split_basket_total_rub == store.total_rub == total
    if total == 250:
        assert result.split_complete and store.complete_coverage and result.best_single_store_total_rub == total
        assert result.items[0].best_offer.purchase.available_sale_units is None
        assert any(note.startswith("stock_unknown:") for note in result.warnings)
    else:
        missing = "молоко" if mode == "multiple" else "молоко цельное"
        assert not result.split_complete and not store.complete_coverage and result.best_single_store_total_rub is None
        assert result.split_missing_items == store.missing_items == [missing]
    if "checkout" in options:
        assert not result.checkout.complete and not result.checkout.selected
        assert result.checkout.standard_goods_rub is result.checkout.personalized_goods_rub is None


@pytest.mark.req("R-GROCERY-PRICING.offer", "R-OFFER-FRESHNESS.verification", "R-NO-FABRICATION")
async def test_pricing_respects_the_listing_ceiling_without_reporting_it_as_fresh_stock(monkeypatch, clock):
    _listing_limit(monkeypatch, 1)
    result = await server.compare_prices(
        "молоко", sources=["globus"], eur_rub_rate=100, options={"freshness": {"verify_before_recommendation": True}}
    )
    milk = result.cheapest_comparable
    assert milk.freshness.stock_verified and milk.sale_terms.available is None
    assert price_offer(milk, quantity=1).total_rub == 100
    assert price_offer(milk, quantity=2).total_rub is None


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("legacy", [False, True])
async def test_checkout_repricing_cannot_spend_the_listing_limit_twice(monkeypatch, clock, legacy):
    from .test_checkout import _inputs, _plan

    _listing_limit(monkeypatch, 1)
    result = await server.compare_prices(
        "молоко", sources=["globus"], eur_rub_rate=100, options={"freshness": {"verify_before_recommendation": True}}
    )
    milk = result.cheapest_comparable
    assert milk.freshness.stock_verified and milk.sale_terms.available is None
    # Reprice already checked rows without requesting another verification.
    inputs = _inputs([milk], [milk], queries=("молоко", "молоко цельное"), legacy=legacy)
    report = _plan(inputs)
    assert report.standard_goods_rub is report.personalized_goods_rub is None
    assert not report.selected and not report.complete


# END_BLOCK_VERIFIED_COUNTS
