"""Buyer outcomes and planted wrong answers, never a live marketplace.

START_MODULE_CONTRACT
PURPOSE: Check the grocery replay against independent examples and prove the gate detects bad evidence.
SCOPE: Committed captures, controlled typed offers and counters; no browser, HTTP or history database.
DEPENDS: grocery; mcp_core.sources; pytest; stdlib asyncio,json,pathlib,socket,sqlite3.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.replay; R-GROCERY-BENCHMARK.quality;
       R-GROCERY-BENCHMARK.promotions; R-OFFLINE; R-FIXTURES; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  report: Replay the frozen suite with external I/O guarded.
  test_capture_* / test_checkout_*: Assert decision-level ground truth, not just parser success.
  test_promotions_*: Separate disclosure, opt-in checkout and historical warnings.
  test_score_*: Supply wrong predictions, missing evidence and a damaged pin.
END_MODULE_MAP
"""

import asyncio
import json
import socket
import sqlite3
from pathlib import Path

import pytest
from mcp_core.sources import CATEGORY_PRESETS


@pytest.fixture(scope="module")
def report():
    def forbidden(*args, **kwargs):
        pytest.fail("the offline benchmark attempted network or history I/O")

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", forbidden)
        guard.setattr(socket, "create_connection", forbidden)
        guard.setattr(sqlite3, "connect", forbidden)
        import grocery

        return asyncio.run(grocery.run_suite())


@pytest.fixture(scope="module")
def cases(report):
    return {case["case_id"]: case for case in report["cases"]}


@pytest.mark.req("R-GROCERY-BENCHMARK", "R-GROCERY-BENCHMARK.replay", "R-OFFLINE", "R-FIXTURES")
def test_capture_coverage_is_distinct_from_domain_and_whole_catalog_coverage(report, cases):
    assert report["passed"], report["errors"]
    assert len(cases) == len(report["cases"])
    assert set(report["coverage"]["sources"]) == set(CATEGORY_PRESETS["grocery"])
    assert report["coverage"]["captures"] >= 16
    assert report["coverage"]["catalog_complete"] is False
    assert {"eggs", "oils", "meat", "staples"} <= set(report["coverage"]["domain_only_categories"])
    milk = cases["milk-magnit"]
    assert milk["source"] == "magnit" and milk["version"] == 1
    assert milk["fixture_sha256"] == "a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5"
    assert milk["captured_at"] == "2026-12-04" and milk["extraction"] == "json"
    assert cases["coffee-globus"]["extraction"] == "html"
    assert cases["eggs-grade"]["fixture_sha256"] is None
    assert report["freshness"] == dict.fromkeys(
        ["cache_hit", "fetched_at", "cache_age_seconds", "source_updated_at"], "unknown"
    )
    assert report["metrics"]["offer_freshness_accuracy"]["value"] is None
    assert {"promotion_catalog", "stacking", "delivery", "offer_freshness"} <= report["unmeasured"].keys()


@pytest.mark.req("R-GROCERY-BENCHMARK.replay", "R-COMPARE-BASKET.store", "R-COMPARE-BASKET.lines")
def test_checkout_same_chain_is_not_one_store_and_weight_is_not_pack_count(cases):
    eda = cases["eda-branches"]["actual"]
    assert eda["best_store_key"] == "perekryostok_dn3hm"
    assert eda["best_single_store_total_rub"] == 380  # 2 × 125 + 130
    assert eda["split_basket_total_rub"] == 300  # 2 × 100 + 100
    assert cases["eda-milk-pick"]["actual"]["store_key"] == "pyaterochka_qygwe"
    assert cases["eda-apples-pick"]["actual"]["store_key"] == "pyaterochka_pocwr"
    assert cases["fresh-food"]["actual"]["split_basket_total_rub"] == 262.86  # 85.99 + 176.87
    assert cases["fresh-food"]["actual"]["best_single_store_total_rub"] == 301.01  # 85.99 + 2 × 107.51
    assert cases["fresh-apples"]["actual"]["surplus"] == 0.1
    assert cases["fresh-apples"]["actual"]["estimated"] is True
    assert cases["wrong-store-metro"]["actual"]["count"] == 0


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-COMPARE-UNIT-PRICE", "R-NO-FABRICATION")
def test_checkout_uses_declared_attributes_and_preserves_unknowns(report, cases):
    eggs = cases["eggs-grade"]["actual"]
    assert eggs["product_id"] == "c1-large" and eggs["unit_price_unit"] == "pcs"
    assert (eggs["sale_units"], eggs["purchased_quantity"], eggs["line_total_rub"]) == (1, 15, 125)
    assert cases["olive-type"]["actual"]["unit_price_rub"] == 820
    assert cases["coffee-volume"]["actual"]["line_total_rub"] == 645.99
    assert cases["milk-lenta-sold-out"]["actual"]["in_stock"] is False
    assert cases["milk-lenta-sold-out"]["actual"]["price_rub"] is None
    assert cases["stock-unknown"]["actual"]["in_stock"] is None
    assert cases["stock-required"]["actual"]["product_id"] is None
    assert cases["incomplete-basket"]["actual"]["split_complete"] is False
    assert cases["incomplete-basket"]["actual"]["best_single_store_total_rub"] is None
    assert report["metrics"]["product_matching_precision"]["denominator"] >= 8
    assert report["metrics"]["attribute_mismatch_rate"]["denominator"] >= 6
    assert report["metrics"]["basket_calculation_accuracy"]["denominator"] >= 5


@pytest.mark.req("R-GROCERY-BENCHMARK.promotions", "R-COMPARE-CONDITIONAL-PRICE", "R-PRICE-HISTORY.analysis")
def test_promotions_disclosed_are_not_necessarily_applicable_or_historically_verified(report, cases):
    card = cases["milk-magnit"]["actual"]
    assert card["price_kind"] == "card" and card["price_native"] == 92.99 and card["price_rub"] is None
    assert card["unit_price_rub"] is None
    first = cases["milk-lavka-first"]["actual"]
    assert first["price_rub"] == 99 and first["first_order_price_rub"] == 49
    assert cases["metro-multi"]["actual"]["split_basket_total_rub"] == 1242  # 3 × (218 + 196)
    assert cases["metro-regular"]["actual"]["split_basket_total_rub"] == 964  # 3 × 242 + 2 × 119
    assert cases["metro-under-minimum"]["actual"]["applied_min_qty"] is None
    assert cases["inflated-reference"]["actual"]["suspicious_discount"] is True
    assert cases["no-history"]["actual"]["trend"] == "insufficient_data"
    assert cases["no-history"]["actual"]["median_price_rub"] is None
    assert report["metrics"]["promotion_discovery_recall"]["denominator"] >= 8
    assert report["metrics"]["promotion_applicability_accuracy"]["denominator"] >= 4
    assert report["metrics"]["false_discount_rate"]["denominator"] >= 2


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-GROCERY-BENCHMARK.promotions")
def test_score_counts_false_positives_and_misses_with_distinct_denominators():
    import grocery

    # Two accepted positives, a rejected attribute trap, a false match and an abstention.
    rows = []
    for index, (label, predicted) in enumerate(
        [(True, True), (True, True), (False, False), (False, True), (True, False)]
    ):
        rows.append(
            {
                "case_id": f"pair-{index}",
                "category": "eggs",
                "expected": {"matched": label, "promotion_type": "card" if label else None, "discount_applied": label},
                "actual": {
                    "matched": predicted,
                    "promotion_type": "card" if predicted else None,
                    "discount_applied": predicted,
                },
            }
        )
    rows.append({"case_id": "missed", "category": "oils", "expected": {"matched": True}, "actual": {"matched": False}})
    result = grocery.score(rows)
    assert not result["passed"]
    metrics = result["metrics"]
    assert metrics["product_matching_precision"]["value"] == 2 / 3
    assert metrics["product_matching_recall"]["value"] == 2 / 4
    assert metrics["attribute_mismatch_rate"]["value"] == 1 / 2
    assert metrics["promotion_discovery_precision"]["value"] == 2 / 3
    assert metrics["promotion_discovery_recall"]["value"] == 2 / 3
    assert metrics["false_discount_rate"]["value"] == 1 / 3
    assert metrics["store_identity_accuracy"]["denominator"] == 0
    assert metrics["store_identity_accuracy"]["value"] is None
    assert {error["case_id"] for error in result["errors"]} == {"pair-3", "pair-4", "missed"}


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-NO-FABRICATION")
def test_score_missing_unknown_and_zero_never_agree_and_duplicates_cannot_pad_coverage():
    import grocery

    row = {
        "case_id": "unknown-stock",
        "category": "meat",
        "expected": {"in_stock": None, "price_rub": None, "sale_units": 1},
        "actual": {"in_stock": False, "sale_units": True},
    }
    result = grocery.score([row])
    assert {e["field"] for e in result["errors"]} == {"in_stock", "price_rub", "sale_units"}
    assert result["metrics"]["availability_accuracy"]["value"] == 0
    assert not grocery.score([{**row, "actual": {**row["expected"], "price_rub": 0}}])["passed"]
    for invalid in ([], [row, row], [{**row, "expected": {}}], [{**row, "version": True}]):
        with pytest.raises(ValueError):
            grocery.score(invalid)


@pytest.mark.req("R-GROCERY-BENCHMARK.replay", "R-FIXTURES")
def test_capture_redirection_and_wrong_pin_fail_before_parsing():
    import grocery

    manifest = json.loads(Path(__file__).with_name("grocery_cases.json").read_text(encoding="utf-8"))
    spec = manifest["captures"]["milk-magnit"]
    for bad in ({"fixture_sha256": "0" * 64}, {"file": "../search_milk.json"}, {"source": "unregistered"}):
        with pytest.raises(ValueError):
            grocery.read_capture({**spec, **bad})


@pytest.mark.req("R-GROCERY-BENCHMARK.replay", "R-GROCERY-BENCHMARK.quality", "R-NO-FABRICATION")
async def test_reviewed_extension_keeps_its_pin_and_fails_on_a_fabricated_stock_claim():
    import grocery

    observed = {
        "case_id": "reviewed-stock",
        "version": 1,
        "source": "magnit",
        "category": "dairy",
        "fixture_sha256": "a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5",
        "expected": {"in_stock": True},
        "actual": {"in_stock": False},
    }
    extended = await grocery.run_suite(extra=[observed])
    assert extended["passed"] is False
    assert extended["errors"] == [{"case_id": "reviewed-stock", "field": "in_stock", "expected": True, "actual": False}]
    assert extended["cases"][-1]["captured_at"] == "2026-12-04"
    with pytest.raises(ValueError, match="pin"):
        await grocery.run_suite(extra=[{**observed, "source": "metro"}])


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-GROCERY-BENCHMARK.promotions")
def test_partial_source_coverage_and_subscription_are_not_buyer_savings(cases):
    assert cases["limited-discovery"]["actual"]["complete"] is False
    assert cases["subscription-guard"]["actual"]["line_total_rub"] == 170
    assert cases["subscription-guard"]["actual"]["conditional_kind"] == "subscription"
    assert cases["subscription-guard"]["actual"]["conditional_price_rub"] == 110
    assert cases["unknown-combination"]["actual"]["discount_applied"] is False
    assert cases["unknown-combination"]["actual"]["line_total_rub"] == 300


@pytest.mark.req("R-GROCERY-BENCHMARK.promotions", "R-GLOBUS-CONNECTOR.prices", "R-GLOBUS-CONNECTOR.units")
def test_two_prices_in_the_cheese_capture_have_different_buyers(cases):
    # 918987_ST: 19599 kopecks «по карте», 23999 «без карты». The latter buys 180 g.
    case = cases["cheese-globus-piece"]
    for facts in (case["expected"], case["actual"]):
        assert facts["price_rub"] == 239.99 and facts["unit_price_rub"] == 1333.28
        assert facts["card_price_rub"] == 195.99
        assert facts["conditional_note"] == "195.99 RUB with card"


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-GROCERY-BENCHMARK.replay")
def test_report_identifies_the_labelled_subset_and_untested_denominators(report):
    coverage = report["coverage"]
    assert coverage["labelled_offers"] >= 31
    assert coverage["labelled_offers"] < coverage["captured_offers"]
    assert coverage["captured_offers"] >= 68
    assert coverage["promotion_labels"] >= 22
    assert report["metrics"]["offer_freshness_accuracy"]["meets_threshold"] is None
    assert report["metrics"]["price_role_accuracy"]["meets_threshold"] is True
    assert report["failed_metrics"] == report["insufficient_support"] == []


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-COMPARE-BASKET.store")
async def test_collapsing_branches_in_an_adapter_breaks_the_single_order_gate(monkeypatch):
    import grocery
    from compare_connector import adapters

    original = adapters._SEARCH_IMPLS["yandex_eda"]

    async def collapse(query, limit):
        batch = await original(query, limit)
        for offer in batch:
            offer.store_key = "pooled"
        return batch

    monkeypatch.setitem(adapters._SEARCH_IMPLS, "yandex_eda", collapse)
    result = await grocery.run_suite()
    assert not result["passed"]
    assert {"store_identity_accuracy", "basket_calculation_accuracy"} <= set(result["failed_metrics"])
    assert {
        "case_id": "eda-branches",
        "field": "best_single_store_total_rub",
        "expected": 380,
        "actual": 300,
    } in result["errors"]
