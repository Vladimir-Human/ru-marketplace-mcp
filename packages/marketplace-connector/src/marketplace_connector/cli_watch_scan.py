"""One scan per invocation. External schedulers own cadence, presentation and delivery.

START_MODULE_CONTRACT
PURPOSE: Run the same watch scan as MCP, returning a JSON document and an automation-friendly exit code.
SCOPE: Handler only; no printing, persistent process, plans or notifications.
DEPENDS: marketplace_connector.cli_dx shared parser and registry loader; mcp_core.errors; asyncio, json.
LINKS: M-CLI-WATCH-SCAN; M-MARKETPLACE-CLI-DX; M-WATCH-SCAN; R-GROCERY-WATCH.cli; R-STDOUT.
END_MODULE_CONTRACT
START_MODULE_MAP
  run_watch_scan_cli: Parse arguments following watchlist check. Return stdout, stderr, exit code.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json

from mcp_core.errors import BadRequestError

from marketplace_connector.cli_dx import _load_compare_module, _parse_args, _QuietParser


# START_CONTRACT: run_watch_scan_cli
# PURPOSE: Execute an explicit one-shot check from an external client. No manual prices.
# INPUTS: Optional watch id, filter JSON, CLI-only local DB path. Otherwise use the opt-in environment.
# OUTPUTS: JSON including new events and coverage. 0 complete, 1 incomplete/disabled, 2 invalid input.
# SIDE_EFFECTS: Same as run_watchlist_scan; no direct stream writes or delivery.
def run_watch_scan_cli(argv: list[str]) -> tuple[str, str, int]:
    parser = _QuietParser(
        prog="marketplace-mcp watchlist check",
        allow_abbrev=False,
        description="Scan one batch of saved grocery watches. Parse events even on partial results (exit 1).",
        epilog=(
            "Examples: marketplace-mcp watchlist check --json; "
            'marketplace-mcp watchlist check --watch-id 7 --options \'{"unit":"kg"}\'. '
            "Use next_after_watch_id as options.after_watch_id to continue. No scheduling or delivery."
        ),
    )
    parser.add_argument("--watch-id", type=int, help="Positive id of one saved watch; omit for the next batch.")
    parser.add_argument("--options", default="{}", help="JSON object with optional watch filters or after_watch_id.")
    parser.add_argument("--db", help="Explicit local watchlist; otherwise use the watchlist environment.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON (default).")
    args, out, _err, code = _parse_args(parser, argv)
    invalid = ("", "Invalid watchlist check arguments; see marketplace-mcp watchlist check --help.\n", 2)
    if args is None:
        return invalid if code else (out, "", 0)
    if len(args.options) > 16384:
        return invalid
    try:
        options = json.loads(args.options)
        if not isinstance(options, dict):
            return invalid
        compare = _load_compare_module()
        result = asyncio.run(compare.run_watchlist_scan(watch_id=args.watch_id, options=options, db_path=args.db))
    except (BadRequestError, ValueError, RecursionError, OverflowError):
        return invalid
    except Exception:
        return "", "Watch scan unavailable. Check the local setup.\n", 1
    return result.model_dump_json() + "\n", "", 0 if result.complete else 1


# END_CONTRACT: run_watch_scan_cli
