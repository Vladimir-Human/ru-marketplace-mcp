"""One observed pack shortage is evidence about that offer, not the entire market."""

# START_MODULE_CONTRACT
# PURPOSE: Check an unmatched quantity line explains a known pack limit without repricing the basket.
# SCOPE: In-process compare_basket with controlled time and search; no history or transport.
# DEPENDS: compare_connector.basket, freshness, models_output, server; mcp_core.cache, offer_context; FastMCP, pytest, datetime.
# LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.lines; R-COMPARE-BASKET.math; R-NO-FABRICATION.
#        R-COMPARE-BASKET.freshness; R-OFFER-FRESHNESS.compatibility.
# KEYWORDS: partial total, reported limit, fixed pack, stock evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _offer / compare: Supply dated grocery rows to the public tool, not precomputed basket answers.
# test_pack_limit_explains_only_an_unmatched_line: Cross the known stock boundary with one changed count.
# test_cached_pack_limit_at_basket_time_without_a_freshness_policy: Age a real cache hit during a later search.
# test_*: Hold eligibility, amount ranking, alternative choices and requested card checks constant.
# END_MODULE_MAP

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import basket, freshness, server
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms
from fastmcp import Client
from mcp_core import offer_context
from mcp_core.cache import TTLCache

_NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)
_MILK = "Молоко 2,5% 900 мл"


def _offer(title=_MILK, price=81, available=2, **changes):
    row = MarketOffer(
        source="globus",
        store_key="5011",
        product_id=str(price),
        title=title,
        price_rub=price,
        in_stock=True,
        sale_terms=SaleTerms(available=available),
        freshness=OfferFreshness(fetched_at=_NOW),
    )
    return row.model_copy(update=changes)


@pytest.fixture
def compare(monkeypatch):
    clock = SimpleNamespace(now=lambda tz: _NOW)
    monkeypatch.setattr(freshness, "datetime", clock)
    monkeypatch.setattr(basket, "datetime", clock)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,compare")
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)

    async def run(*milk, litres=2, verify=False, card=None, strings=False):
        async def search(query, limit):
            return list(milk) if query == "молоко" else [_offer("Яйца С1 10 шт", 72, 1)]

        monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
        monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
        items = [
            {"query": "молоко", "quantity": litres, "unit": "l", "required_attributes": {"fat": "2.5%"}},
            {"query": "яйца", "quantity": 10, "unit": "pcs"},
        ]
        args = {
            "items": ["молоко", "яйца"] if strings else items,
            "sources": ["globus"],
            "in_stock_only": True,
            "eur_rub_rate": 100,
            "options": {"freshness": {"require_fresh": True, "verify_before_recommendation": verify}},
        }
        async with Client(server.mcp) as client:
            return (await client.call_tool("compare_basket", args)).structured_content

    return run


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
async def test_pack_limit_explains_only_an_unmatched_line(compare):
    stocked = await compare(_offer(available=3))
    milk = stocked["items"][0]
    purchase = milk["best_offer"]["purchase"]
    assert (purchase["sale_units"], purchase["purchased_quantity"], purchase["surplus"]) == (3, 2.7, 0.7)
    assert milk["best_offer"]["price_rub"] == 81 and purchase["line_total_rub"] == 243
    assert (
        stocked["split_complete"] and stocked["best_single_store_total_rub"] == stocked["split_basket_total_rub"] == 315
    )
    assert not any(note.startswith("stock_shortage:") for note in milk["warnings"])

    short = await compare(_offer(available=2))
    milk, eggs = short["items"]
    (store,) = short["single_store_totals"]
    assert short["complete"] and not short["split_complete"] and not store["complete_coverage"]
    assert milk["best_offer"] is None and milk["store_prices_rub"] == {}
    assert short["split_missing_items"] == store["missing_items"] == ["молоко"]
    assert store["item_prices_rub"] == {"яйца": 72} and store["total_rub"] == short["split_basket_total_rub"] == 72
    assert short["best_single_store"] is short["best_single_store_total_rub"] is short["split_savings_rub"] is None
    assert not any(note.startswith("stock_shortage:") for note in eggs["warnings"] + short["warnings"])
    assert "stock_shortage: one offer needs 3 packs; reported limit: 2" in milk["warnings"], short["warnings"]


@pytest.mark.req("R-COMPARE-BASKET.lines")
async def test_exact_pack_boundary_and_numeric_only_note(compare):
    row = _offer(available=3, brand="untrusted brand", product_id="untrusted id")
    exact = await compare(row, litres=2.7)
    assert exact["best_single_store_total_rub"] == 315
    assert not _shortages(exact)
    over = await compare(row, litres=2.700001)
    assert over["split_basket_total_rub"] == 72 and not over["split_complete"]
    assert _shortages(over) == ["stock_shortage: one offer needs 4 packs; reported limit: 3"]


def _shortages(data):
    return [note for note in data["items"][0]["warnings"] if note.startswith("stock_shortage:")]


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize(
    "row",
    [
        _offer("Молоко 3,2% 900 мл"),
        _offer("Молоко 2,5% до 900 мл", sale_terms=SaleTerms(available=2, volume_ml=900)),
        _offer(price_kind="card"),
        _offer(in_stock=False),
        _offer(store_key=""),
        _offer(available=-1),
        _offer(available=0),
        _offer(available=2.5),
        _offer(sale_terms=SaleTerms(available=True)),
        _offer(sale_terms=SaleTerms(available=2, stock_step=True)),
        _offer(sale_terms=SaleTerms(available=2, stock_step=0)),
        _offer(sale_terms=SaleTerms(listing_limit=2)),
        _offer(freshness=OfferFreshness()),
        _offer(freshness=OfferFreshness(fetched_at=_NOW, stock_cache_age_s=301)),
    ],
)
async def test_no_pack_claim_without_eligible_stock_evidence(compare, row):
    data = await compare(row)
    assert data["split_missing_items"] == ["молоко"] and data["split_basket_total_rub"] == 72
    assert not _shortages(data)


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize("available", [2, 3])
async def test_unranked_or_outlying_offer_is_not_a_shortage_explanation(compare, available):
    stale = OfferFreshness(fetched_at=_NOW, cache_age_s=301)
    others = [_offer(price=p, available=3, freshness=stale) for p in (90, 95, 100, 110)]
    data = await compare(_offer(price=1, available=available), *others)
    assert data["split_missing_items"] == ["молоко"]
    assert not _shortages(data)
    assert any(n.startswith("line_outlier:") for n in data["items"][0]["warnings"]) == (available == 3)


@pytest.mark.req("R-COMPARE-BASKET.lines")
async def test_usable_alternative_unknown_count_and_strings_stay_unchanged(compare):
    alternative = await compare(_offer(), _offer(price=99, available=3))
    assert alternative["best_single_store_total_rub"] == 369 and not _shortages(alternative)
    unknown = await compare(_offer(available=None))
    assert unknown["best_single_store_total_rub"] == 315 and not _shortages(unknown)
    assert any(note.startswith("stock_unknown:") for note in unknown["warnings"])
    legacy = await compare(_offer(), strings=True)
    assert legacy["best_single_store_total_rub"] == 153 and not _shortages(legacy)


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store", "R-COMPARE-BASKET.freshness")
@pytest.mark.parametrize(
    ("listed", "store", "limit", "explain"),
    [(2, 5011, 2, False), (3, 5012, 2, False), (3, 5011, None, False), (3, 5011, 2, True)],
)
async def test_required_card_check_needs_a_count_at_the_same_store(compare, listed, store, limit, explain):
    checked = []

    async def card(product_id_or_url):
        checked.append(product_id_or_url)
        milk = product_id_or_url == "81"
        return {
            "product_id": product_id_or_url,
            "title": _MILK if milk else "Яйца С1 10 шт",
            "price_rub": int(product_id_or_url),
            "store_id": store if milk else 5011,
            "in_stock": True,
            "stock_max": limit if milk else 1,
        }

    data = await compare(_offer(available=listed), verify=True, card=card)
    assert sorted(checked) == (["72"] if listed == 2 else ["72", "81"])
    assert data["split_missing_items"] == ["молоко"] and data["split_basket_total_rub"] == 72
    assert bool(_shortages(data)) is explain


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.freshness", "R-OFFER-FRESHNESS.compatibility")
@pytest.mark.parametrize(("ttl_s", "lookup_age"), [(60, 58), (600, 299)])
@pytest.mark.parametrize(("delay_s", "available", "explain"), [(1, 2, True), (2, 2, False), (2, 3, False)])
async def test_cached_pack_limit_at_basket_time_without_a_freshness_policy(
    monkeypatch, ttl_s, lookup_age, delay_s, available, explain
):
    # A hit expires at its TTL; the observation-only age limit is inclusive. Cross each while fetching eggs.
    tick = 0
    clock = SimpleNamespace(now=lambda tz: _NOW + timedelta(seconds=tick))
    for module in (offer_context, freshness, basket):
        monkeypatch.setattr(module, "datetime", clock)
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,compare")
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    cache = TTLCache(ttl_s=ttl_s, clock=lambda: tick)
    cached = _offer(available=available, freshness=None)
    cache.set("молоко", cached)
    tick = lookup_age
    calls = []

    async def search(query, limit):
        nonlocal tick
        calls.append(query)
        if query == "молоко":
            return [cache.get(query)]
        tick += delay_s
        return [_offer("Яйца С1 10 шт", 72, 1, freshness=OfferFreshness(fetched_at=clock.now(UTC)))]

    async def card(product_id_or_url):
        calls.append(product_id_or_url)

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
    args = {
        "items": [
            {"query": "молоко", "quantity": 2, "unit": "l"},
            {"query": "яйца", "quantity": 10, "unit": "pcs"},
        ],
        "sources": ["globus"],
        "in_stock_only": True,
        "eur_rub_rate": 100,
    }
    async with Client(server.mcp) as client:
        data = (await client.call_tool("compare_basket", args)).structured_content

    assert calls == ["молоко", "яйца"] and cache.stats.hits == 1
    assert cached.freshness is None and cached.sale_terms.available == available
    milk = data["items"][0]["best_offer"]
    if available == 3:
        assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 315
        assert milk["purchase"]["sale_units"] == 3
        receipt = milk["freshness"]
        assert receipt["cache_hit"] and receipt["cache_age_s"] == lookup_age and receipt["status"] == "fresh"
    else:
        assert milk is None and data["split_missing_items"] == ["молоко"]
        assert data["single_store_totals"][0]["total_rub"] == data["split_basket_total_rub"] == 72
    assert _shortages(data) == (["stock_shortage: one offer needs 3 packs; reported limit: 2"] if explain else [])
