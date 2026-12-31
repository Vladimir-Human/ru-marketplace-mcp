"""Offline grocery gate and conservative interpretation of whitelisted matrix rows.

START_MODULE_CONTRACT
PURPOSE: Reject buyer-level regressions and prevent transport failures from being labelled parser drift.
SCOPE: Real frozen suite, planted scalar error and synthetic matrix metadata; no history read, network or schedule.
DEPENDS: grocery_benchmark; pytest; stdlib json,pathlib.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.quality; R-GROCERY-BENCHMARK.canary; R-LIVE-MATRIX; R-DRIFT.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_gate_*: Verify JSON, zero/nonzero exits, attribution and metrics on a bad checkout.
  test_canary_*: Check code semantics, unavailable probes, privacy and same-item price differences.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import grocery_benchmark

    return grocery_benchmark


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-OFFLINE")
def test_gate_reports_a_specific_bad_checkout_and_an_undefined_metric_is_not_perfect(gate, capsys):
    assert gate.main() == 0
    baseline = json.loads(capsys.readouterr().out)
    assert baseline["passed"] and baseline["metrics"]["offer_freshness_accuracy"]["value"] is None
    planted = {
        "case_id": "wrong-split",
        "category": "basket",
        "expected": {"split_basket_total_rub": 300},
        "actual": {"split_basket_total_rub": 200},
    }
    assert gate.main(extra=[planted]) == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["passed"]
    assert report["errors"] == [
        {"case_id": "wrong-split", "field": "split_basket_total_rub", "expected": 300, "actual": 200}
    ]
    metric = report["metrics"]["basket_calculation_accuracy"]
    assert metric["value"] < metric["threshold"] == 1
    assert metric["numerator"] == metric["denominator"] - 1


def _row():
    probe = {"state": "healthy", "error_code": None, "priced": 1, "requests": 1, "latency_s": 0.2}
    return {
        "source": "metro",
        "state": "healthy",
        "error_code": None,
        "listing": {**probe, "items": 2},
        "card": probe,
        "listing_card_delta": None,
    }


@pytest.mark.req("R-GROCERY-BENCHMARK.canary", "R-LIVE-MATRIX.whitelist", "R-DRIFT")
@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("needs_human", "challenge_required"),
        ("refused", "rate_limited"),
        ("refused", "permission_denied"),
        ("inconclusive", "transport_down"),
        ("inconclusive", "timeout"),
        ("inconclusive", "not_found"),
        ("inconclusive", "budget_skipped"),
        ("inconclusive", "retry_after_skipped"),
        ("inconclusive", "budget_interrupted"),
    ],
)
def test_canary_unavailable_and_not_found_are_not_parser_verdicts(gate, state, code):
    row = _row()
    row["card"].update(state=state, error_code=code, priced=0)
    row.update(state=state, error_code=code, message="do not echo diagnostics")
    assert gate.classify_canary(row) == {"status": "inconclusive", "reason": code}


@pytest.mark.req("R-GROCERY-BENCHMARK.canary", "R-LIVE-MATRIX.delta", "R-DRIFT")
def test_canary_difference_needs_two_measured_probes_and_unknown_is_not_drift(gate):
    row = _row()
    assert gate.classify_canary(row)["status"] == "healthy"
    row["listing_card_delta"] = {"listing_rub": 120, "card_rub": 114}
    assert gate.classify_canary(row) == {"status": "observed", "reason": "listing_card_delta"}
    for bad in (None, {}, {"listing_rub": 100, "card_rub": True}):
        assert gate.classify_canary({**row, "card": None, "listing_card_delta": bad})["status"] == "inconclusive"
    for bad in ({"priced": True}, {"priced": 0}, {"requests": 0}, {"error_code": "unknown secret detail"}):
        result = gate.classify_canary({**row, "card": {**row["card"], **bad}})
        assert result["status"] == "inconclusive" and "secret" not in str(result)
    row.update(state="drift", card=None, listing_card_delta=None)
    row["listing"].update(state="drift", items=0, priced=0)
    assert gate.classify_canary(row) == {"status": "inconclusive", "reason": "empty_listing"}
    row["listing"]["error_code"] = row["error_code"] = "parser_drift"
    assert gate.classify_canary(row) == {"status": "drift", "reason": "parser_drift"}


@pytest.mark.req("R-GROCERY-BENCHMARK.canary", "R-DRIFT")
def test_canary_rejects_contradictory_or_malformed_evidence(gate):
    row = _row()
    for delta in ({"listing_rub": 1, "card_rub": True}, {"listing_rub": 50, "card_rub": 50}):
        assert gate.classify_canary({**row, "listing_card_delta": delta})["status"] == "inconclusive"
    row["listing"].update(state="drift", error_code="parser_drift", priced=0)
    assert gate.classify_canary(row)["status"] == "inconclusive"  # summary still says healthy
    row.update(state="drift", error_code="parser_drift")
    row["card"].update(state="needs_human", error_code="challenge_required", priced=0)
    assert gate.classify_canary(row) == {"status": "inconclusive", "reason": "challenge_required"}


@pytest.mark.req("R-GROCERY-BENCHMARK.replay", "R-GROCERY-BENCHMARK.quality", "R-OFFLINE")
def test_gate_names_the_broken_capture_and_stage_when_an_adapter_disappears(gate, monkeypatch, capsys):
    from compare_connector import adapters

    monkeypatch.delitem(adapters._SEARCH_IMPLS, "magnit")
    assert gate.main() == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["errors"] == [{"case_id": "milk-magnit", "field": "adapter", "reason": "KeyError"}]
