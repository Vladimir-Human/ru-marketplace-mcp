"""Operator-only local feedback workflow for marketplace-mcp; return text, do not print."""
# START_MODULE_CONTRACT
# PURPOSE: Keep review, promotion, export, deletion and quality checks off the submission tool.
# SCOPE: Local JSON in, validated JSON out. Never edit code, write fixtures, replace baselines or fetch data.
# DEPENDS: marketplace_connector.cli_dx; mcp_core.feedback; stdlib argparse,json,pathlib.
# LINKS: M-MARKETPLACE-CLI-FEEDBACK; M-MARKETPLACE-CLI-DX; M-FEEDBACK; R-FEEDBACK; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _parser / _load_run: Closed subcommands and bounded JSON replay files.
# run_feedback_cli: Return (stdout, stderr, exit code), including nonzero status on quality regression.
# END_MODULE_MAP

from __future__ import annotations

import argparse
import json
from pathlib import Path

from mcp_core.feedback import (
    FeedbackDisabled,
    FeedbackInput,
    FeedbackReview,
    FeedbackStorageError,
    FeedbackStore,
    ReplayRow,
    assess_replays,
    read_feedback_json,
)

from marketplace_connector.cli_dx import _parse_args, _QuietParser

__all__ = ["run_feedback_cli"]


# START_BLOCK_OPERATOR_INPUT
def _parser() -> _QuietParser:
    parser = _QuietParser(
        prog="marketplace-mcp feedback",
        allow_abbrev=False,
        description="Local queue only. Set MCP_FEEDBACK_DB to a dedicated absolute local path to opt in. "
        "Use JSON files, not free text in shell arguments. Retention: 30 days or 1000 records.",
    )
    commands = parser.add_subparsers(dest="verb", required=True)
    commands.add_parser("list", help="List pending feedback.")
    commands.add_parser("export", help="Return all active redacted records as JSON.")
    commands.add_parser("prune", help="Apply retention now instead of on next submission.")
    submit = commands.add_parser("submit", help="Save one structured signal; discard comments.")
    submit.add_argument("--input", type=Path, required=True, help="FeedbackInput JSON file (64 KiB maximum).")
    review = commands.add_parser("review", help="Decide one pending report: confirmed or dismissed.")
    review.add_argument("feedback_id")
    review.add_argument(
        "--input", type=Path, required=True, help="FeedbackReview JSON with decision and verified facts."
    )
    promote = commands.add_parser(
        "promote", allow_abbrev=False, help="Emit a candidate case, never a fixture or code change."
    )
    promote.add_argument("feedback_id")
    promote.add_argument(
        "--case", type=Path, required=True, help="An offline v1 replay row that reproduces the defect."
    )
    promote.add_argument(
        "--fixture", type=Path, required=True, help="Pinned connector fixture with adjacent provenance."
    )
    promote.add_argument("--confirm", action="store_true", required=True, help="Approve linking this case.")
    delete = commands.add_parser("delete", allow_abbrev=False, help="Erase one local report.")
    delete.add_argument("feedback_id")
    delete.add_argument("--confirm", action="store_true", required=True)
    measure = commands.add_parser(
        "measure", help="Compare two JSON arrays of v1 rows; exit 1 on any outstanding failure."
    )
    measure.add_argument("--before", type=Path, required=True)
    measure.add_argument("--after", type=Path, required=True)
    return parser


def _load_run(path: Path) -> list[ReplayRow]:
    data = read_feedback_json(path, max_bytes=4 * 1024 * 1024)
    if not isinstance(data, list) or not 1 <= len(data) <= 10000:
        raise ValueError("a nonempty set of replay rows is required")
    return [ReplayRow.model_validate(row) for row in data]


# END_BLOCK_OPERATOR_INPUT


# START_BLOCK_COMMAND
def _run(store: FeedbackStore, args: argparse.Namespace) -> tuple[object, int]:
    if args.verb in ("list", "export"):
        records = [row.model_dump() for row in store.export() if args.verb == "export" or row.status == "pending"]
        return {"version": 1, "records": records}, 0
    if args.verb == "submit":
        signal = FeedbackInput.model_validate(read_feedback_json(args.input))
        return store.submit(signal).model_dump(), 0
    if args.verb == "review":
        decision = FeedbackReview.model_validate(read_feedback_json(args.input))
        return store.review(args.feedback_id, decision).model_dump(), 0
    if args.verb == "promote":
        row = ReplayRow.model_validate(read_feedback_json(args.case))
        case = store.promote(args.feedback_id, row, fixture=args.fixture, confirm=args.confirm)
        return case.model_dump(), 0
    if args.verb == "delete":
        return {"deleted": store.delete(args.feedback_id, confirm=args.confirm)}, 0
    if args.verb == "prune":
        return {"pruned": store.prune()}, 0
    report = assess_replays(store.export(), _load_run(args.before), _load_run(args.after))
    return report.model_dump(), 0 if report.passed else 1


def run_feedback_cli(argv: list[str]) -> tuple[str, str, int]:
    """The entrypoint owns stdout. Never echo untrusted arguments, validation text or filesystem paths."""
    args, out, _err, code = _parse_args(_parser(), argv)
    if args is None:
        if code:
            return "", "Invalid feedback arguments. See marketplace-mcp feedback --help.\n", 2
        return out, "", 0
    try:
        result, code = _run(FeedbackStore(), args)
    except FeedbackDisabled:
        return "", "Local feedback disabled: configure MCP_FEEDBACK_DB with an absolute local path.\n", 2
    except FeedbackStorageError:
        return "", "Local feedback store unavailable or corrupt. Check the dedicated database.\n", 1
    except ValueError:
        return "", f"Feedback {args.verb} rejected. Check inputs, review status and pinned evidence.\n", 2
    return json.dumps(result, allow_nan=False) + "\n", "", code


# END_BLOCK_COMMAND
