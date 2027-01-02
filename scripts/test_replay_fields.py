"""Exercise the offline command on a pinned, reviewed replay pair.

START_MODULE_CONTRACT
PURPOSE: Distinguish a wrong result from invalid evidence and accept the corrected observation.
SCOPE: Synthetic flags on an existing source/pin pair, never a local feedback queue or a live request.
DEPENDS: grocery_benchmark; mcp_core.feedback; pytest; json,pathlib.
LINKS: M-GROCERY-BENCHMARK; R-FEEDBACK.replay; R-GROCERY-BENCHMARK.replay; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_pinned_replay_flags: Gate a correction, a regression and an unreviewed source/pin pair.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from mcp_core.feedback import ReplayRow, assess_replays


@pytest.mark.req("R-FEEDBACK.replay", "R-GROCERY-BENCHMARK.replay", "R-GROCERY-BENCHMARK.quality", "R-OFFLINE")
def test_pinned_replay_flags(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import grocery_benchmark

    expected = {"promotion_applied": False, "variant_match": True, "package_match": False, "price_verified": True}
    case = {
        "case_id": "reviewed-flags",
        "version": 1,
        "source": "magnit",
        "category": "dairy",
        "fixture_sha256": "a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5",
        "expected": expected,
    }
    before = ReplayRow(**case, actual={**expected, "package_match": True})
    after = ReplayRow(**case, actual=expected)
    assert assess_replays([], [before], [after]).fixed == [after.case_id]
    corrected = after.benchmark_input()
    assert corrected == {**case, "actual": expected}
    status = grocery_benchmark.main(extra=[corrected])
    report = json.loads(capsys.readouterr().out)
    assert status == 0 and report["passed"] and report["pricing"]["passed"], report["errors"]
    assert report["coverage"]["by_group"]["extension"] == 1

    assert grocery_benchmark.main(extra=[before.benchmark_input()]) == 1
    assert json.loads(capsys.readouterr().out)["errors"] == [
        {"case_id": after.case_id, "field": "package_match", "expected": False, "actual": True}
    ]
    assert grocery_benchmark.main(extra=[{**corrected, "source": "metro"}]) == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["field"] == "invalid_evidence"
