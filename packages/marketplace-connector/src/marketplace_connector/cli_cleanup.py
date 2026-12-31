"""Local-only CLI adapter. Only the outer CLI prints; the preview precedes every cleanup apply."""
# START_MODULE_CONTRACT
# PURPOSE: Parse browser stop, cleanup and doctor --cleanup with explicit, non-abbreviated consent.
# SCOPE: No PID, endpoint, profile or directory arguments. Never start a browser or run a marketplace check.
# DEPENDS: marketplace_connector.cli_dx; mcp_core.transport.cleanup,lifecycle (lazy); stdlib.
# LINKS: M-CLI-CLEANUP; M-MARKETPLACE; M-SAFE-CLEANUP; M-BROWSER-LIFECYCLE; R-MANAGED-LIFECYCLE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# stop: Explicitly stop a verified managed browser, optionally preview instead.
# cleanup: Run a scoped local inventory, optionally apply its exact candidates after printing them.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable

from marketplace_connector.cli_dx import _parse_args, _QuietParser


def _timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 < seconds <= 120:
        raise ValueError
    return seconds


def stop(argv: list[str]) -> tuple[str, str, int]:
    parser = _QuietParser(
        prog="marketplace-mcp browser stop",
        allow_abbrev=False,
        description="Drain operations and stop only the verified scraping Chrome.",
    )
    parser.add_argument("--timeout", type=_timeout, default=20.0, metavar="SECONDS")
    parser.add_argument("--dry-run", action="store_true")
    options, out, err, code = _parse_args(parser, argv)
    if options is None:
        return out, err, code
    from mcp_core.transport import lifecycle

    if options.dry_run:
        state = lifecycle.inspect_browser()
        action = "would stop" if state.owned else "keep"
        return f"Browser (dry-run): {state.state} -> {action}\n", "", 0
    result = asyncio.run(lifecycle.stop_browser(timeout_s=options.timeout))
    if not result["ok"]:
        return "", f"Browser stop refused or incomplete: {result['state']}.\n", 1
    return f"Stopped managed Chrome PID {result['pid']} ({result['method']}).\n", "", 0


def cleanup(
    argv: list[str], *, preview: Callable[[str], None] | None = None, doctor: bool = False
) -> tuple[str, str, int]:
    parser = _QuietParser(
        prog="marketplace-mcp doctor" if doctor else "marketplace-mcp cleanup",
        allow_abbrev=False,
        description="List local cleanup candidates. No changes without an explicit --apply.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default).")
    if doctor:
        parser.add_argument("--cleanup", action="store_true", required=True)
        parser.add_argument("--local", action="store_true")
        parser.add_argument("--no-cdp", action="store_true")
    else:
        mode.add_argument("--apply", action="store_true", help="Apply only the previewed and reverified candidates.")
        parser.add_argument("--timeout", type=_timeout, default=20.0, metavar="SECONDS")
    parser.add_argument("--processes", action="store_true", help="Inspect orphaned managed Chrome processes.")
    parser.add_argument("--artifacts", action="store_true", help="Inspect stale project artifacts.")
    parser.add_argument("--json", action="store_true")
    for category in ("recording", "audit", "eval"):
        parser.add_argument(
            f"--{category}-days",
            type=int,
            metavar="DAYS",
            help=f"Expire empty temporary {category} directories after DAYS; saved data is retained.",
        )
    options, out, err, code = _parse_args(parser, argv)
    if options is None:
        return out, err, code
    from mcp_core.transport import cleanup as manager

    try:
        retention = manager.Retention(options.recording_days, options.audit_days, options.eval_days)
    except ValueError:
        return "", "Retention must be between 1 and 36500 days.\n", 2
    plan = manager.plan_cleanup(
        processes=options.processes or not options.artifacts,
        artifacts=options.artifacts or not options.processes,
        retention=retention,
        check_profile=not (doctor and options.no_cdp),
    )
    report = plan.public()
    text = json.dumps(report) if options.json else manager.format_plan(report)
    if doctor or not options.apply:
        return text + "\n", "", 0 if plan.complete else 1
    if preview is None:
        return "", "No preview available; refusing cleanup.\n", 1
    preview(text)
    result = asyncio.run(manager.apply_cleanup(plan, timeout_s=options.timeout))
    detail = f"Cleanup: removed {result['removed']}; skipped {result['skipped']}."
    if result["browser"]:
        detail += f" Browser: {result['browser']['state']}."
    return (json.dumps(result) if options.json else detail) + "\n", "", 0 if result["ok"] else 1
