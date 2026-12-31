"""Deal evidence from the shipped, provenance-pinned search fixtures; no live stores.

START_MODULE_CONTRACT
PURPOSE: Verify the native price role rather than inferring a campaign from a cheap-looking number.
SCOPE: Public search parsers, one transport-only replay and scoped native observations.
DEPENDS: compare_connector.deal_adapters, deals, server; registered grocery parsers; pytest.
LINKS: M-COMPARE-DEAL-ADAPTERS; R-COMPARE-GROCERY-DEALS; R-FIXTURES; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  _items: Replay checked-in search evidence through the source parser and public item model.
  test_native_*: Assert direct, conditional, ambiguous and online-only roles independently.
  test_observer_* / test_metro_*: Observe non-persistent terms and exercise real isolated search.
END_MODULE_MAP
"""

import asyncio
import json
from importlib import import_module
from pathlib import Path

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer, SourceOutcome
from mcp_core.cache import TTLCache
from mcp_core.sources import BY_NAME

PACKAGES = Path(__file__).resolve().parents[2]


def _fixture(source, filename):
    path = PACKAGES / BY_NAME[source].package / "tests" / "fixtures" / filename
    return path.read_text(encoding="utf-8")


def _items(source, filename):
    module = BY_NAME[source].module.removesuffix(".server")
    parser = import_module(f"{module}.parser")
    text = _fixture(source, filename)
    if source == "globus":
        return parser.parse_search_html(text)[0]
    if source == "vkusvill":
        model = import_module(f"{module}.models_output").VkusvillProduct
        return [model.model_validate(row) for row in parser.parse_search(text, page=1)["items"]]
    raw = json.loads(text)
    if source in {"magnit", "lenta"}:
        model = getattr(import_module(f"{module}.models_output"), f"{source.title()}Product")
        args = {"store_code": "992301"} if source == "magnit" else {}
        return [model.model_validate(row) for row in parser.parse_search(raw, **args)["items"]]
    if source in {"auchan", "metro"}:
        return parser.parse_search_payload(raw)["items"]
    if source == "pyaterochka":
        return parser.parse_search_products(raw)
    if source == "perekrestok":
        return parser.parse_search_feed(raw)[0]
    if source == "av":
        return parser.parse_search_payload(raw, query="сыр", page=1, tier="cdp", sort="popular")[0].items
    if source == "dixy":
        return parser.parse_search_payload(raw, query="молоко", page=1, tier="cdp")[0].items
    if source == "lavka":
        return parser.parse_search_response(raw, limit=20)[0]
    assert source == "yandex_eda"
    return parser.parse_fts_search_response(raw, limit=20)[0]


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES", "R-NO-FABRICATION")
def test_native_coffee_search_distinguishes_card_bulk_and_posted_discount():
    rows = _items("globus", "search_coffee_live.html")
    assert [r.price_rub for r in rows] == [645.99, 335.99, 499.99]
    from compare_connector.deal_adapters import native_terms

    (direct,), (card,), (bulk,) = [native_terms("globus", r) for r in rows]
    assert direct.promotion_type == "direct_discount" and direct.old_price_rub == 679.99
    assert direct.advertised_discount_pct == 5 and direct.conditional_price_rub is None
    assert card.promotion_type == "loyalty_price" and card.conditional_price_rub == 299.99
    assert card.old_price_rub is None and card.loyalty_program == "globus"
    assert bulk.promotion_type == "multi_buy" and bulk.conditional_price_rub == 399.99
    assert bulk.min_quantity == 2 and bulk.quantity_unit == "pcs"


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES")
def test_native_program_in_result_is_the_shared_profile_id():
    from datetime import UTC, datetime

    from compare_connector.deal_adapters import native_terms
    from compare_connector.deal_models import DealCandidate, DealRequest
    from compare_connector.deals import rank_deals

    item = _items("globus", "search_coffee_live.html")[1]
    offer = MarketOffer(
        source="globus",
        product_id=item.product_id,
        title=item.title,
        store_key="5011",
        in_stock=item.in_stock,
        price_rub=item.price_rub,
    )
    candidate = DealCandidate(offer, observed_at="2026-12-21T10:00:00Z", fresh=True, terms=native_terms("globus", item))
    request = DealRequest(include_conditional=True, loyalty_profile={"loyalty_programs": ["globus_card"]})
    data = rank_deals(request, [candidate], now=datetime(2026, 12, 21, 10, 1, tzinfo=UTC))
    (card,) = data.alternatives
    assert card.loyalty_program == "globus_card" and card.eligibility == "eligible"
    assert card.conditional_price_rub == 299.99 and card.regular_price_rub == 335.99
    assert card.advertised_savings_rub == 36 and card.savings_unknown


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES", "R-COMPARE-CONDITIONAL-PRICE")
def test_native_x5_and_auchan_multiple_roles_do_not_stack_or_invent_a_price():
    milk = _items("pyaterochka", "search_milk.json")
    auchan = _items("auchan", "search_milk_live.json")
    from compare_connector.deal_adapters import native_terms

    assert not native_terms("pyaterochka", milk[0])  # loyalty points are not a lower price
    direct, bulk = native_terms("pyaterochka", milk[3])
    assert milk[3].price_rub == 94.99 and direct.old_price_rub == 119.99
    assert bulk.promotion_type == "multi_buy" and bulk.conditions == "от 3 шт"
    assert bulk.conditional_price_rub == 76.78 and bulk.min_quantity == 3 and bulk.loyalty_program is None
    assert not native_terms("auchan", next(r for r in auchan if r.cashback_percent == 5))
    direct, tier = native_terms("auchan", next(r for r in auchan if r.progressive_discount_min_qty == 2))
    assert direct.advertised_discount_pct == 10 and tier.advertised_discount_pct == 29
    assert tier.min_quantity == 2 and tier.conditional_price_rub is None and tier.stackable is None


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES", "R-NO-FABRICATION")
def test_native_clearance_and_thresholds_preserve_the_actual_unit_and_partial_dates():
    fruit, cheese, paste = _items("vkusvill", "search_discounts.html")
    from compare_connector.deal_adapters import native_terms

    (kg,), (piece,), (clearance,) = [native_terms("vkusvill", r) for r in (fruit, cheese, paste)]
    assert (kg.min_quantity, kg.quantity_unit, kg.conditional_price_rub) == (0.7, "kg", 196)
    assert (piece.min_quantity, piece.quantity_unit, piece.conditional_price_rub) == (2, "pcs", 72)
    assert piece.ends_at is None and "06.12" in piece.conditions  # a year was not supplied
    assert clearance.promotion_type == "clearance" and clearance.old_price_rub == 110
    assert clearance.campaign_name == "Исчезающий вид"


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES", "R-NO-FABRICATION")
def test_native_lavka_first_order_and_lenta_ambiguous_card_or_subscription():
    lavka = _items("lavka", "search_milk.json")
    lenta = _items("lenta", "search_milk.json")
    magnit = _items("magnit", "search_milk.json")
    from compare_connector.deal_adapters import native_terms

    (sale,), (first,), (another,) = [native_terms("lavka", r) for r in lavka]
    assert sale.old_price_rub == 109 and sale.advertised_discount_pct == 4
    assert first.promotion_type == another.promotion_type == "first_order"
    assert (first.conditional_price_rub, another.conditional_price_rub) == (49, 72)
    # Lenta parser coalesces isSubscriptionPrice and isLoyaltyCardPrice into one field.
    (ambiguous,) = native_terms("lenta", lenta[0])
    assert ambiguous.promotion_type == "unknown" and ambiguous.conditional_price_rub == 229.99
    assert ambiguous.loyalty_program is None and ambiguous.advertised_discount_pct == 19
    assert not native_terms("lenta", lenta[1])  # out of stock, old discount badge suppressed
    (card,) = native_terms("magnit", magnit[0])
    assert card.promotion_type == "loyalty_price" and card.conditional_price_rub == 92.99
    assert magnit[0].price_rub is None and not native_terms("magnit", magnit[1])


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-FIXTURES", "R-NO-FABRICATION")
def test_native_sale_and_card_roles_on_other_public_listings():
    per = _items("perekrestok", "search_coffee.json")
    av = _items("av", "search_cheese.json")
    dixy = _items("dixy", "search_milk.json")
    eda = _items("yandex_eda", "search_apples.json")
    from compare_connector.deal_adapters import native_terms

    assert native_terms("perekrestok", per[0])[0].old_price_rub == 499.99
    assert native_terms("av", next(r for r in av if r.product_id == "388097"))[0].advertised_discount_pct == 22
    assert native_terms("dixy", next(r for r in dixy if r.xml_id == "2000271385"))[0].old_price_rub == 99.99
    (card,) = native_terms("dixy", next(r for r in dixy if r.xml_id == "2000335387"))
    assert card.promotion_type == "loyalty_price" and card.conditional_price_rub == 159.9
    assert native_terms("yandex_eda", next(r for r in eda if r.old_price_rub == 176))[0].advertised_discount_pct == 38


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-COMPARE-GROCERY-DEALS.coverage", "R-OFFLINE")
async def test_observer_is_call_local_and_not_needed_for_regular_offers(monkeypatch):
    item = _items("globus", "search_coffee_live.html")[0]
    offer = MarketOffer(
        source="globus",
        title=item.title,
        product_id=item.product_id,
        store_key="5011",
        price_rub=item.price_rub,
        in_stock=item.in_stock,
        url=item.url,
    )
    original = offer.model_dump()
    from compare_connector.deal_adapters import observe_native
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    observe_native(offer, item)  # Outside a deals call there must be no state or effect.
    observed = asyncio.Event()
    other_done = asyncio.Event()

    async def run_source(name, query, limit):
        # Same object intentionally reused in two overlapping requests; only the first saw native evidence.
        if query == "Кофе":
            observe_native(offer, item)
            observed.set()
            await other_done.wait()
        else:
            await observed.wait()
            other_done.set()
        return SourceOutcome(source=name, status="ok", offers_returned=1, observed_at="2026-12-21T10:00:00Z"), [offer]

    async def run(query):
        return await search_deals(
            DealRequest(query=query), run_source=run_source, resolve_sources=server._resolve_compare_sources
        )

    async with asyncio.timeout(3):
        direct, ordinary = await asyncio.gather(run("Кофе"), run("Классический"))
    (sale,) = direct.promotions
    assert sale.regular_price_rub == 645.99 and sale.advertised_savings_rub == 34
    assert sale.promotion_unit_price_rub == 1435.53 and sale.history_status == "unknown"
    assert not ordinary.promotions and ordinary.alternatives[0].regular_price_rub == 645.99
    assert not (await run("молотый")).promotions and offer.model_dump() == original


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-COMPARE-GROCERY-DEALS.coverage", "R-FIXTURES", "R-OFFLINE")
async def test_metro_real_registry_and_search_use_online_tier_not_offline_minimum(monkeypatch):
    metro = import_module(BY_NAME["metro"].module)
    filename = "search_online_levels_live.json"
    item = next(row for row in _items("metro", filename) if row.article == "469749")
    assert item.price_rub == 242 and item.offline_price_rub == 219
    from compare_connector.deal_adapters import native_terms
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    (online,) = native_terms("metro", item)
    assert (online.min_quantity, online.conditional_price_rub, online.advertised_discount_pct) == (3, 218, 10)
    calls = []

    async def replay(method, url, *, json_body=None):
        calls.append((method, json_body["variables"]["text"]))
        return 200, _fixture("metro", filename)

    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro")
    monkeypatch.setitem(server.SOURCES, "metro", metro)
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(metro, "_cache", TTLCache(ttl_s=60, max_entries=4))
    monkeypatch.setattr(metro, "_request_raw", replay)
    data = await search_deals(
        DealRequest(query="молоко", include_conditional=True),
        run_source=server._run_source,
        resolve_sources=server._resolve_compare_sources,
    )
    assert calls == [("POST", "молоко")] and not data.promotions
    (tier,) = data.alternatives
    assert tier.source == "metro" and tier.store_key == "10" and tier.observed_at
    assert tier.promotion_type == "multi_buy" and tier.min_quantity == 3
    assert tier.conditional_price_rub == 218 and tier.regular_price_rub == 242 and tier.eligibility == "unknown"
    assert not data.complete and not data.sources_failed
