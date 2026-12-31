"""Operator-only canary comparison and controlled structural baseline maintenance."""
# START_MODULE_CONTRACT
# PURPOSE: Surface a specific affected path in doctor; never fetch to learn or approve a baseline.
# SCOPE: Already-fetched live data and an isolated checkout-only offline replay subprocess; no stdout writes.
# DEPENDS: M-BASELINES,M-BASELINE-CATALOG,M-RESILIENCE,M-MARKETPLACE-CLI-DX; stdlib collections.abc,os,pathlib,re,subprocess,sys,tempfile,typing.
# LINKS: M-CLI-BASELINE; R-GOLDEN-BASELINES.selfcheck; R-GOLDEN-BASELINES.update; R-GOLDEN-BASELINES.replay.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# run_reviewed_probe: Preserve the native tri-state, promote only a reached structural mismatch.
# _replay: Read candidate structures only from the installed checkout and its own pinned fixtures.
# run_baseline_cli: Return text and exit status for the main CLI dispatcher.
# END_MODULE_MAP

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from mcp_core import baseline_catalog as catalog
from mcp_core import resilience as R
from mcp_core.baselines import Shape, compare_shapes, observations

from marketplace_connector.cli_dx import _parse_args, _QuietParser


# START_BLOCK_CANARY
def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def _diagnose(source: str, result: Any, seen: dict[str, Shape]) -> Any:
    status, native = _get(result, "status"), _get(result, "checks")
    if not seen or source not in catalog.SOURCE_NAMES or not isinstance(native, Mapping):
        return result
    if status not in {"success", "inconclusive", "drift_detected"}:
        return result  # the operator CLI validates malformed output as a hard checker failure
    checks = dict(native)
    listing = {"wildberries": "search_v9", "detsky_mir": "category"}.get(source, "search")
    layers = catalog.load_catalog()["sources"][source]["layers"]
    changed = False
    for key, check in native.items():
        state = _get(check, "state")
        if state not in ("healthy", "drift"):
            continue  # blocked, incomplete and unrecognized probes supply no structural verdict
        if key == listing:
            signals = ("probe.raw", "probe.search")
        elif key == "card":
            signals = ("probe.card", "probe.raw_card")
        else:
            continue
        for signal in signals:
            # A second, named input is useful where a canary inspects the
            # raw card rather than the normalized offer. Do not infer a
            # live observation from the mere existence of a fixture.
            reference = "input.card" if signal == "probe.raw_card" else signal
            if reference == "probe.card" and reference not in layers:
                reference = "card"
            if reference not in layers:
                continue
            if signal in seen:
                problems = compare_shapes(
                    layers[reference],
                    seen[signal],
                    live=True,
                    raw=signal.startswith("probe.raw") and state == "healthy",
                )
                if not problems:
                    continue
                explanation = f"shape_drift: {signal}: {problems[0]}"
                verdict = "drift"
            elif signal.replace("probe.", "unavailable.") in seen and state == "healthy":
                explanation = "structural evidence unavailable"
                verdict = "inconclusive"
            else:
                continue
            # Doctor prints the reason even when notes are hidden. Keep existing
            # native failures (especially no_prices and retry delays) verbatim.
            if state == "drift":
                checks[f"{key}.baseline"] = R.selfcheck_entry(verdict, reason=explanation)
            else:
                entry = dict(check) if isinstance(check, Mapping) else check.model_dump()
                checks[key] = {
                    **entry,
                    "state": verdict,
                    "ok": False if verdict == "drift" else None,
                    "reason": explanation,
                }
            if verdict == "drift":
                status = "drift_detected"
            elif status == "success":
                status = "inconclusive"
            changed = True
            break
    if not changed:
        return result
    out = dict(result) if isinstance(result, Mapping) else result.model_dump()
    out.update(status=status, checks={k: v if isinstance(v, Mapping) else v.model_dump() for k, v in checks.items()})
    if "healthy" in out:
        out["healthy"] = False if status == "drift_detected" else None
    return out


async def run_reviewed_probe(source: str, tool: Callable[[], Awaitable[Any]]) -> Any:
    """Run exactly one native canary, capturing only structural evidence in this task."""
    with observations() as seen:
        result = await tool()
    return _diagnose(source, result, seen)


# END_BLOCK_CANARY
# START_BLOCK_MAINTENANCE
class _ReplayUnavailable(Exception):
    """A bounded, non-upstream explanation safe to display to the operator."""


def _replay(source: str | None) -> dict[str, Any]:
    here = Path(__file__).resolve()
    root = here.parent.parent.parent.parent.parent
    script = root / "scripts/check_baselines.py"
    if (
        root / "packages/marketplace-connector/src/marketplace_connector/cli_baseline.py" != here
        or not script.is_file()
        or script.resolve() != script
    ):
        raise _ReplayUnavailable(
            "Fixture replay requires the source checkout. Use validate --catalog-only for packaged evidence."
        )
    # Keep pytest, jsdom and all fake transports out of the operator process.
    # No configured official APIs, proxies, history, Chrome settings or Python
    # import-path overrides cross into the fixture reader.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    args = [sys.executable, "-I", str(script), "--candidate"]
    if source:
        args.append(source)
    # Some dev dependencies resolve a home directory at import. Never point
    # that lookup at the operator's real browser/user profile.
    with tempfile.TemporaryDirectory(prefix="baseline-") as scratch:
        env.update(HOME=scratch, USERPROFILE=scratch, APPDATA=scratch, LOCALAPPDATA=scratch, XDG_CACHE_HOME=scratch)
        result = subprocess.run(args, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
    if result.returncode:
        # Do not copy stderr: it may contain upstream text, paths or logs.
        if result.stderr.strip() == b"fixture provenance check failed":
            raise _ReplayUnavailable("Fixture provenance mismatch. Run scripts/check_provenance.py before review.")
        error = "Offline replay failed. Check the frozen dev environment, pinned fixtures and jsdom installation."
        for name in catalog.SOURCE_NAMES:
            if result.stderr.startswith((name + ": fixture replay failed").encode()):
                error = f"{name}: {error}"
                break
        raise _ReplayUnavailable(error)
    return catalog.read_candidates(result.stdout, source)


def _review(
    command: str, source: str | None, *, reason: str | None, confirm: str | None, catalog_only: bool
) -> tuple[str, str, int]:
    current = catalog.load_catalog(creating=source if command != "validate" else None)["sources"]
    if catalog_only:
        return f"Valid catalogue: {len(current)} sources. No fixture replay.\n", "", 0
    measured = _replay(source)
    changes: list[str] = []
    for name, new in sorted(measured.items()):
        previous = current.get(name, {})
        diff = catalog.diff_source(previous, new)
        if not diff:
            continue
        changes.append(f"{name}: v{previous.get('version', 0)} -> v{previous.get('version', 0) + 1}")
        changes.extend("  " + line for line in diff)
        if command == "diff":
            token = catalog.approval(name, previous, new)
            changes.append(f"  Review before update --source {name} --reason <reason> --confirm {token}")
    if not changes:
        return f"Verified {len(measured)} source(s) offline; no structural changes.\n", "", 0
    text = "\n".join(changes) + "\n"
    if command != "update" or not source or not reason or not confirm:
        return text, "", 1
    version = catalog.update_source(source, measured[source], reason=reason, confirm=confirm)
    return text + f"Approved {source} v{version}: {reason}.\n", "", 0


def run_baseline_cli(argv: list[str]) -> tuple[str, str, int]:
    """Validate/diff never write. Decline by omitting confirmation or passing --reject."""
    parser = _QuietParser(
        prog="marketplace-mcp baseline",
        allow_abbrev=False,
        description="Offline captured response baselines. Review a diff before updating one source.",
    )
    parser.add_argument("command", choices=("validate", "diff", "update"))
    parser.add_argument("--source", help="Canonical marketplace name; required for update.")
    parser.add_argument("--catalog-only", action="store_true", help="Validate packaged metadata without replay.")
    parser.add_argument("--reason", choices=catalog.REASONS, help="Record why the reviewed shape changed.")
    parser.add_argument("--confirm", help="Exact review identifier from diff.")
    parser.add_argument("--reject", action="store_true", help="Decline a proposed update without writing.")
    args, out, _, code = _parse_args(parser, argv)
    invalid = ("", "Invalid baseline arguments; see marketplace-mcp baseline --help.\n", 2)
    if args is None:
        return invalid if code else (out, "", 0)
    flags = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if len(flags) != len(set(flags)):
        return invalid
    if args.source is not None and args.source not in catalog.SOURCE_NAMES:
        return invalid
    if args.catalog_only and (args.command != "validate" or args.source):
        return invalid
    if args.command == "update":
        if not args.source:
            return invalid
        if args.reject and not args.reason and args.confirm is None:
            return "Update declined; catalogue unchanged.\n", "", 0
        if args.reject or not args.reason or not re.fullmatch("[0-9a-f]{64}", args.confirm or ""):
            return "", "Update requires --reason and --confirm from a reviewed diff; catalogue unchanged.\n", 2
    elif args.reject or args.reason or args.confirm is not None:
        return invalid
    try:
        return _review(
            args.command, args.source, reason=args.reason, confirm=args.confirm, catalog_only=args.catalog_only
        )
    except _ReplayUnavailable as exc:
        return "", str(exc) + "\n", 2
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return (
            "",
            "Invalid/unavailable catalogue, incomplete replay or stale approval. Check provenance and rerun diff.\n",
            2,
        )


# END_BLOCK_MAINTENANCE
