"""Round-trip reviewed scalar facts into the offline scorecard, never a live report or local queue.

START_MODULE_CONTRACT
PURPOSE: Keep a confirmed match comparable and a generic basket cost distinct from a split or single order.
SCOPE: Public capture pin, typed in-memory ReplayRow projections and the offline CI entry point.
DEPENDS: mcp_core.feedback; grocery; grocery_benchmark; pytest; json,pathlib.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.replay; R-FEEDBACK.replay; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  _reviewed: Typed test observations with one committed pin; no queue access.
  _REPLAY_V1: Independent compatibility matrix for every journal fact and its scorecard contribution.
  test_*: Alias and collision handling, distinct cost roles and a second buyer-pricing gate.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from mcp_core.feedback import ReplayRow


@pytest.fixture
def benchmark(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import grocery_benchmark

    monkeypatch.syspath_prepend(str(grocery_benchmark.BENCHMARK))
    import grocery

    return grocery


def _reviewed(case_id, expected, actual):
    return ReplayRow(
        case_id=case_id,
        version=1,
        source="magnit",
        category="dairy",
        fixture_sha256="a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5",
        expected=expected,
        actual=actual,
    ).benchmark_input()


# Independent v1 compatibility matrix: example label, then its only vote. None means journal-only;
# "agreement" still gates equality but must not change any metric denominator.
_REPLAY_V1 = {
    "product_match": (False, "attribute_mismatch_rate"),
    "variant_match": (False, "agreement"),
    "package_match": (False, "agreement"),
    "in_stock": (False, "availability_accuracy"),
    "store_match": (False, None),
    "region_match": (False, None),
    "promotion_applied": (False, "agreement"),
    "substitution_ok": (False, None),
    "recommendation_ok": (False, None),
    "parser_ok": (False, None),
    "price_verified": (False, "agreement"),
    "fresh": (True, None),
    "price_rub": (1, "price_role_accuracy"),
    "price_native": (1, "price_role_accuracy"),
    "card_price_rub": (1, "price_role_accuracy"),
    "unit_price_rub": (1, "unit_price_accuracy"),
    "package_quantity": (1, "package_quantity_accuracy"),
    "weight_g": (1, None),
    "volume_ml": (1, None),
    "basket_total_rub": (1, "basket_calculation_accuracy"),
    "split_basket_total_rub": (1, "basket_calculation_accuracy"),
    "best_single_store_total_rub": (1, "basket_calculation_accuracy"),
    "price_kind": ("card", "price_role_accuracy"),
}


@pytest.mark.req("R-FEEDBACK.replay", "R-GROCERY-BENCHMARK.replay")
def test_all_replay_facts_have_an_explicit_scorecard_policy():
    schema = ReplayRow.model_json_schema(mode="validation")["properties"]
    for side in ("expected", "actual"):
        assert schema[side]["properties"].keys() == _REPLAY_V1.keys()


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-GROCERY-BENCHMARK.replay", "R-FEEDBACK.replay")
@pytest.mark.parametrize("field", _REPLAY_V1)
def test_reviewed_fact_boundary_and_its_only_vote(benchmark, field):
    value, vote = _REPLAY_V1[field]
    row = _reviewed("reviewed-field", {field: value}, {field: value})
    unknown = _reviewed("unknown-field", {field: None}, {field: None})
    with pytest.raises(ValueError):
        _reviewed("missing-field", {field: value}, {})
    invalid = 1 if isinstance(value, bool) else False
    with pytest.raises(ValueError):
        _reviewed("wrong-type", {field: value}, {field: invalid})
    if vote is None:
        for case in (row, unknown):
            with pytest.raises(ValueError, match="unrecognised fact"):
                benchmark.score([case])
        return

    result = benchmark.score([row])
    assert result["passed"]
    counts = {name: m["denominator"] for name, m in result["metrics"].items() if m["denominator"]}
    assert counts == ({} if vote == "agreement" else {vote: 1})
    assert row["expected"] == row["actual"] == {field: value}
    if field == "product_match":
        with pytest.raises(ValueError, match="boolean label"):
            benchmark.score([unknown])
        return
    kept = benchmark.score([unknown])
    assert kept["passed"] and kept["metrics"]["unknown_preservation"]["denominator"] == 1
    missed = benchmark.score([{**unknown, "actual": {}}])
    assert not missed["passed"] and missed["errors"][0]["missing"]
    assert missed["metrics"]["unknown_preservation"]["numerator"] == 0


@pytest.mark.req("R-GROCERY-BENCHMARK.replay", "R-FEEDBACK.replay")
def test_product_match_is_an_alias_not_an_extra_vote(benchmark):
    mistaken = _reviewed("wrong-milk", {"product_match": False}, {"product_match": True})
    exact = _reviewed("right-milk", {"product_match": True}, {"product_match": True})
    result = benchmark.score([mistaken, exact])
    assert not result["passed"]
    assert result["metrics"]["product_matching_precision"]["value"] == 0.5
    assert result["metrics"]["attribute_mismatch_rate"]["value"] == 1
    assert result["metrics"]["product_matching_recall"]["denominator"] == 1
    assert benchmark.score([{**exact, "actual": {"matched": True}}])["passed"]
    assert exact["expected"] == exact["actual"] == {"product_match": True}
    for side in ("actual", "expected"):
        for value in (True, False):
            with pytest.raises(ValueError, match="collision"):
                benchmark.score([{**exact, side: {"product_match": True, "matched": value}}])


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_unspecified_basket_cost_cannot_be_relabelled_as_a_split_or_a_single(benchmark):
    good = _reviewed("right-order", {"basket_total_rub": 255}, {"basket_total_rub": 255})
    bad = _reviewed("wrong-order", {"basket_total_rub": 255}, {"basket_total_rub": 200})
    result = benchmark.score([good, bad])
    assert result["metrics"]["basket_calculation_accuracy"]["value"] == 0.5
    assert result["errors"] == [{"case_id": "wrong-order", "field": "basket_total_rub", "expected": 255, "actual": 200}]
    for role in ("split_basket_total_rub", "best_single_store_total_rub"):
        with pytest.raises(ValueError):
            benchmark.score([{**good, "actual": {role: 255}}])
    with pytest.raises(ValueError):
        benchmark.score([good, good])


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-GROCERY-BENCHMARK.promotions", "R-FEEDBACK.replay")
def test_command_gates_both_the_pinned_feedback_and_separate_pricing_cases(benchmark, capsys):
    import grocery_benchmark

    facts = {"product_match": True, "basket_total_rub": 255}
    row = _reviewed("reviewed-order", facts, facts)
    assert grocery_benchmark.main(extra=[row]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metrics"]["basket_calculation_accuracy"]["denominator"] == 11
    assert report["metrics"]["product_matching_precision"]["denominator"] == 19
    assert report["metrics"]["offer_freshness_accuracy"]["value"] is None
    assert report["pricing"]["passed"] and report["pricing"]["metrics"]["offer_freshness_accuracy"]["denominator"] >= 6
    assert grocery_benchmark.main(extra=[{**row, "fixture_sha256": "0" * 64}]) == 1
    assert not json.loads(capsys.readouterr().out)["passed"]


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-COMPARE-CHECKOUT.delivery")
def test_wrong_delivered_total_blocks_even_if_original_score_is_green(benchmark, capsys, monkeypatch):
    import grocery_benchmark
    from compare_connector import checkout

    original = checkout.plan_checkout

    def omit_fees(*args, **kwargs):
        result = original(*args, **kwargs)
        if result.total_rub is not None:
            result.total_rub = result.personalized_goods_rub
        return result

    monkeypatch.setattr(checkout, "plan_checkout", omit_fees)
    assert grocery_benchmark.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["passed"] and not report["pricing"]["passed"]
    assert report["metrics"]["basket_calculation_accuracy"]["value"] == 1
    assert {"case_id": "post-reduction-fee", "field": "total_rub", "expected": 155, "actual": 150} in report["pricing"][
        "errors"
    ]


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-FEEDBACK.replay")
def test_generic_amount_and_match_labels_must_be_valid(benchmark):
    for facts in ({"basket_total_rub": True}, {"basket_total_rub": "12"}, {"product_match": 1}):
        with pytest.raises(ValueError):
            benchmark.score([{"case_id": "bad-review", "category": "dairy", "expected": facts, "actual": facts}])
