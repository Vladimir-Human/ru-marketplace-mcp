#!/usr/bin/env python3
"""Run the offline grocery benchmark. Existing canary rows can be classified separately, never fetched here.

START_MODULE_CONTRACT
PURPOSE: Make grocery quality regressions actionable in CI, without a live marketplace dependency.
SCOPE: Local reviewed examples only. classify_canary accepts an existing live_matrix row in memory;
       no task scheduling, new requests, history reads, raw response data or private diagnostics.
DEPENDS: grocery, grocery_checkout (compare benchmarks); mcp_core.sources,logging; stdlib asyncio,json,logging,pathlib,sys.
LINKS: M-GROCERY-BENCHMARK; M-LIVE-MATRIX; R-GROCERY-BENCHMARK.quality; R-GROCERY-BENCHMARK.canary;
       R-LIVE-MATRIX.whitelist; R-LIVE-MATRIX.delta; R-DRIFT; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  classify_canary: Distinguish structural drift from no evidence or a recorded same-item price difference.
  main: Gate both the original signal suite and the independent decision sample without pooling their votes.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from mcp_core.logging import make_stderr_logger
from mcp_core.sources import CATEGORY_PRESETS

BENCHMARK = Path(__file__).resolve().parents[1] / "packages" / "compare-connector" / "tests" / "benchmark"


# START_BLOCK_CANARY
_UNAVAILABLE = {
    "auth_missing",
    "bad_request",
    "budget_interrupted",
    "budget_skipped",
    "challenge_required",
    "missing_item_id",
    "not_found",
    "permission_denied",
    "rate_limited",
    "retry_after_skipped",
    "timeout",
    "transport_down",
}


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def classify_canary(row: dict[str, Any]) -> dict[str, str]:
    """A healthy *pair* confirms only priced results. It cannot establish stock or discount freshness.

    START_CONTRACT: classify_canary
    INPUTS: One existing, whitelisted live_matrix row. No caller-supplied path or live operation.
    OUTPUTS: Fixed status and reason strings. Ambiguous or unavailable evidence is inconclusive.
    SIDE_EFFECTS: None.
    END_CONTRACT: classify_canary
    """

    def inconclusive(reason: str) -> dict[str, str]:
        return {"status": "inconclusive", "reason": reason}

    if not isinstance(row, dict) or row.get("source") not in CATEGORY_PRESETS["grocery"]:
        return inconclusive("invalid_row")
    listing, card = row.get("listing"), row.get("card")
    if not isinstance(listing, dict) or (card is not None and not isinstance(card, dict)):
        return inconclusive("missing_probe")
    probes = [listing] if card is None else [listing, card]
    for part in [*probes, row]:
        code = part.get("error_code")
        if isinstance(code, str) and code in _UNAVAILABLE:
            return inconclusive(code)
        if code is not None and code != "parser_drift":
            return inconclusive("unknown_error")
    if not all(_positive(probe.get("requests")) for probe in probes):
        return inconclusive("unmeasured")
    if any(p.get("error_code") == "parser_drift" and p.get("state") == "drift" for p in probes):
        if row.get("state") != "drift" or row.get("error_code") != "parser_drift":
            return inconclusive("inconsistent_probe")
        return {"status": "drift", "reason": "parser_drift"}
    # live_matrix also uses state=drift for an unpriced or empty answer. Neither proves a schema change.
    if type(listing.get("items")) is int and listing["items"] == 0:
        return inconclusive("empty_listing")
    if card is None:
        return inconclusive("untested_card")
    if not _positive(listing.get("items")) or not all(_positive(p.get("priced")) for p in probes):
        return inconclusive("unpriced")
    if listing["priced"] > listing["items"] or any(
        part.get("state") != "healthy" or part.get("error_code", "missing") is not None for part in [row, *probes]
    ):
        return inconclusive("inconsistent_probe")
    delta = row.get("listing_card_delta")
    if delta is not None:
        if not isinstance(delta, dict) or not all(_positive(delta.get(k)) for k in ("listing_rub", "card_rub")):
            return inconclusive("invalid_delta")
        if delta["listing_rub"] == delta["card_rub"]:
            return inconclusive("invalid_delta")
        return {"status": "observed", "reason": "listing_card_delta"}
    return {"status": "healthy", "reason": "priced_pair"}


# END_BLOCK_CANARY
# START_BLOCK_OFFLINE_GATE
def main(*, extra: Iterable[dict[str, Any]] = ()) -> int:
    """Exit 0 only on a complete passing sample. The Python API also returns each successful label and trace."""
    sys.path.insert(0, str(BENCHMARK))
    try:
        from grocery import ReplayError, run_suite
        from grocery_checkout import run_pricing
    finally:
        sys.path.pop(0)

    async def evaluate() -> dict[str, Any]:
        report = await run_suite(extra=extra)
        pricing = await run_pricing(reserved_ids={case["case_id"] for case in report["cases"]})
        report["pricing"] = {k: v for k, v in pricing.items() if k != "cases"}
        report["passed"] = report["passed"] and pricing["passed"]
        return report

    try:
        report = asyncio.run(evaluate())
    except ReplayError as exc:
        report = {"passed": False, "errors": [exc.error]}
    except (ValueError, TypeError, KeyError, OSError, ImportError) as exc:
        # A malformed fixture or validation exception can contain raw inputs. Never print its text.
        report = {"passed": False, "errors": [{"field": "invalid_evidence", "reason": type(exc).__name__}]}
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2, sort_keys=True, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    # Keep per-query info out of CI; leave warnings/errors and library callers alone.
    make_stderr_logger().setLevel(logging.WARNING)
    raise SystemExit(main())

# END_BLOCK_OFFLINE_GATE
