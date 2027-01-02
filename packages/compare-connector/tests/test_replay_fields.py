"""Reviewed flags are exact facts, not interchangeable evidence of product eligibility.

START_MODULE_CONTRACT
PURPOSE: Keep strict, nullable replay flags distinct through the grocery scorecard.
SCOPE: In-memory observations, no captured payloads or queue access.
DEPENDS: grocery; pytest.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.quality; R-FEEDBACK.replay; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_reviewed_flag: Preserve true, false, unknown, missing and rejected values.
  test_reviewed_match: Keep independent labels and reject duplicate spellings on either side.
END_MODULE_MAP
"""

import pytest


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-FEEDBACK.replay", "R-NO-FABRICATION")
@pytest.mark.parametrize("field", ["promotion_applied", "variant_match", "package_match", "price_verified"])
def test_reviewed_flag(field):
    import grocery

    row = {"case_id": "reviewed-flag", "category": "dairy"}

    def score(expected, actual):
        return grocery.score([{**row, "expected": {field: expected}, "actual": actual}])

    for label in (True, False, None):
        assert score(label, {field: label})["passed"]
    assert not score(False, {field: True})["passed"]
    assert not score(None, {field: False})["passed"]
    missing = score(None, {})
    assert not missing["passed"] and missing["errors"][0]["missing"]
    assert missing["metrics"]["unknown_preservation"]["value"] == 0
    for invalid in (1, 0.0, "true"):
        with pytest.raises(ValueError):
            score(invalid, {field: True})
        with pytest.raises(ValueError):
            score(True, {field: invalid})


@pytest.mark.req("R-GROCERY-BENCHMARK.quality", "R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_reviewed_match():
    import grocery

    flags = {"variant_match": True, "package_match": False, "price_verified": True}
    expected = {"product_match": False, **flags}
    actual = {"matched": False, **flags}
    row = {"case_id": "reviewed-match", "category": "dairy", "expected": expected, "actual": actual}
    result = grocery.score([row])
    assert result["passed"] and result["cases"][0]["expected"] == actual
    assert result["metrics"]["attribute_mismatch_rate"]["denominator"] == 1
    assert result["metrics"]["product_matching_precision"]["denominator"] == 0
    assert result["metrics"]["offer_freshness_accuracy"]["denominator"] == 0
    assert expected == {"product_match": False, **flags}
    for side in ("expected", "actual"):
        with pytest.raises(ValueError, match="collision"):
            grocery.score([{**row, side: {**expected, "matched": True}}])
        with pytest.raises(ValueError):
            grocery.score([{**row, side: {**flags, "product_match": 0}}])
    with pytest.raises(ValueError):
        grocery.score([{**row, "expected": {**expected, "unreviewed": False}}])
