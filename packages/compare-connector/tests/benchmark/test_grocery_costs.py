"""Exercise the separate discovery and buyer pricing gate with real engines and controlled counterexamples.

START_MODULE_CONTRACT
PURPOSE: Test observed recommendations, groups, fee reversals, eligibility and independent price and stock clocks.
SCOPE: Pinned grocery pools, declared rates, typed local offers and explicit time. No user profile or network.
DEPENDS: grocery_checkout; compare_connector.deals; pytest; asyncio,sqlite3,socket.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.promotions; R-COMPARE-CHECKOUT.delivery;
       R-COMPARE-GROCERY-DEALS.ranking; R-OFFER-FRESHNESS.policy; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  measured: Guard I/O and run the new priced sample.
  test_*: Independently check named outcomes, negative controls and evidence rejection.
END_MODULE_MAP
"""

import asyncio
import socket
import sqlite3

import pytest


@pytest.fixture(scope="module")
def measured():
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected marketplace or history access")

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", forbidden)
        guard.setattr(socket, "create_connection", forbidden)
        guard.setattr(sqlite3, "connect", forbidden)
        import grocery_checkout

        result = asyncio.run(grocery_checkout.run_pricing())
    assert result["passed"], result["errors"]
    return result, {row["case_id"]: row["actual"] for row in result["cases"]}


@pytest.mark.req(
    "R-GROCERY-BENCHMARK.promotions", "R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-GROCERY-DEALS.ranking", "R-OFFLINE"
)
def test_discovery_filters_actual_promotions_not_native_badges(measured):
    result, cases = measured
    coffee = cases["coffee-discovery"]
    assert [q["product_id"] for q in coffee["promotions"]] == ["339373_ST"]
    assert {q["product_id"] for q in coffee["alternatives"]} == {"704929_ST", "137855_ST"}
    assert coffee["promotions"][0]["history_status"] == "unknown"
    assert cases["brand-discovery"]["topics"] == ["Жокей"]
    assert [q["product_id"] for q in cases["brand-discovery"]["alternatives"]] == ["704929_ST"]
    milk = cases["category-discovery"]
    assert milk["topics"] == ["молоко"] and milk["offers_considered"] == 6
    assert len(milk["promotions"]) == 1 and milk["promotions"][0]["store_key"] == "18"
    assert not cases["wrong-size"]["promotions"] and not cases["wrong-size"]["alternatives"]
    limited = cases["limited-discovery-page"]
    assert not limited["complete"] and limited["sources_failed"] == ["metro"]
    assert limited["next_cursor"] == "1" and limited["total_matches"] == 3
    assert not result["coverage"]["catalog_complete"]
    assert result["metrics"]["promotion_discovery_precision"]["denominator"] >= 7
    assert result["metrics"]["promotion_discovery_recall"]["value"] == 1


@pytest.mark.req("R-GROCERY-BENCHMARK.promotions", "R-GROCERY-PRICING.offer", "R-NO-FABRICATION")
def test_quantity_and_store_are_part_of_the_cash_qualification(measured):
    _, cases = measured
    assert cases["card-holder"]["total_rub"] == 599.98  # two times the 299.99 card rate, not the 335.99 sticker
    assert cases["card-unknown"]["eligibility"] == "unknown" and not cases["card-unknown"]["applied"]
    assert cases["card-other-branch"]["total_rub"] == 335.99
    assert cases["bulk-below"]["total_rub"] == 499.99
    assert cases["bulk-below"]["qualifying_total_rub"] == 799.98
    assert cases["bulk-qualified"]["total_rub"] == 799.98
    assert cases["bulk-no-stock"]["total_rub"] is None
    assert not cases["points-not-cash"]["applied"]


@pytest.mark.req("R-GROCERY-BENCHMARK.promotions", "R-COMPARE-CHECKOUT.delivery", "R-BASKET-PROMOTIONS.compatibility")
def test_final_cost_can_reverse_the_best_split_and_respects_compatibility(measured):
    _, cases = measured
    high, low = cases["fee-crossover"], cases["fee-split"]
    assert high["standard_goods_rub"] == low["standard_goods_rub"] == 110
    assert high["total_rub"] == 140 and high["stores"] == ["A"]
    assert low["total_rub"] == 125 and low["stores"] == ["A", "B"]
    assert cases["fee-unknown"]["total_rub"] is None and cases["fee-unknown"]["stores"] == []
    threshold = cases["post-reduction-fee"]
    assert threshold["personalized_goods_rub"] == 150 and threshold["total_rub"] == 155
    assert threshold["standard_total_rub"] == 160 and threshold["extra_rub"] == 5
    assert cases["stackable"]["applied"] == ["pair", "spend"]
    for key in ("exclusive", "stacking-unknown"):
        assert cases[key]["applied"] == ["pair"] and cases[key]["personalized_goods_rub"] == 130
    assert cases["shared-units"]["applied"] == ["mix"]


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-OFFER-FRESHNESS.policy", "R-OFFER-FRESHNESS.observation")
def test_checkout_uses_the_oldest_relevant_evidence_not_reply_time(measured):
    _, cases = measured
    assert cases["age-boundary"]["winner_rub"] == 90
    assert cases["price-only"]["price_status"] == "fresh"
    assert cases["price-only"]["stock_status"] == "unknown"
    assert cases["stock-stale"]["price_status"] == "fresh"
    assert cases["stock-stale"]["stock_status"] == "stale"
    assert cases["clock-missing"]["price_status"] == "unknown"
    assert cases["expired"]["price_status"] == "expired"
    for key in ("price-only", "stock-stale", "clock-missing", "expired", "cache-stale"):
        assert cases[key]["winner_rub"] == 120


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-COMPARE-GROCERY-DEALS.roles")
async def test_leaking_a_restricted_quote_costs_both_precision_and_recall(monkeypatch):
    import grocery_checkout
    from compare_connector import deals

    original = deals.search_deals

    async def leak(*args, **kwargs):
        sample = await original(*args, **kwargs)
        if sample.alternatives:
            sample.promotions.append(sample.alternatives.pop())
        return sample

    monkeypatch.setattr(deals, "search_deals", leak)
    result = await grocery_checkout.run_pricing()
    assert not result["passed"]
    assert result["metrics"]["promotion_discovery_precision"]["value"] < 1
    assert result["metrics"]["promotion_discovery_recall"]["value"] < 1
    assert any(e["case_id"] == "coffee-discovery" and e["field"] == "alternatives" for e in result["errors"])


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-FEEDBACK.replay")
async def test_duplicate_and_unlabelled_pricing_cases_are_not_evidence(measured):
    import grocery_checkout

    result, _ = measured
    rows = result["cases"]
    with pytest.raises(ValueError):
        grocery_checkout.score_pricing([*rows, rows[0]])
    with pytest.raises(ValueError):
        grocery_checkout.score_pricing([{**rows[0], "expected": {}}])
    with pytest.raises(ValueError):
        await grocery_checkout.run_pricing(reserved_ids={"fee-split"})
    assert not grocery_checkout.score_pricing(rows[:1])["passed"]


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-COMPARE-GROCERY-DEALS.coverage")
def test_a_repeated_result_is_not_another_distinct_promotion(measured):
    import grocery_checkout

    result, _ = measured
    coverage = result["coverage"]
    assert coverage["distinct_labelled_deals"] == 4
    assert coverage["labelled_deals"] == 8  # four offers across seven independently labelled requests
    rows = list(result["cases"])
    case = next(row for row in rows if row["case_id"] == "coffee-discovery")
    repeated = {**case["actual"], "promotions": case["actual"]["promotions"] * 2}
    changed = [{**row, "actual": repeated} if row is case else row for row in rows]
    scored = grocery_checkout.score_pricing(changed)
    assert not scored["passed"] and "promotion_discovery_precision" in scored["failed_metrics"]
    assert scored["metrics"]["promotion_discovery_precision"]["value"] == 8 / 9
    assert scored["metrics"]["promotion_discovery_recall"]["value"] == 1


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-NO-FABRICATION")
def test_repeated_evidence_fields_cannot_overwrite_an_unknown_price():
    import grocery_checkout

    with pytest.raises(ValueError, match="duplicate"):
        grocery_checkout.load_cases('{"version": 1, "offer": {"total_rub":null,"total_rub":0}}')
