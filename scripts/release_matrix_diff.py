#!/usr/bin/env python3
"""Compare release matrix evidence offline, pinned to the previous tag and candidate HEAD.

START_MODULE_CONTRACT
PURPOSE: Check the previous-tag matrix comparison required by AGENTS.md without marketplace calls.
SCOPE: Read local Git metadata and the existing whitelisted history only. Never retry or approve a release.
DEPENDS: M-LIVE-MATRIX; Git; stdlib datetime,os,pathlib,re,subprocess,sys,tomllib.
LINKS: M-RELEASE-MATRIX-DIFF, R-LIVE-MATRIX, R-LIVE-MATRIX.release_diff, R-LIVE-MATRIX.snapshot.
START_MODULE_MAP
  _git          local read-only Git metadata
  _history_at   filtered probes from one exact revision and its own package version
  _skipped_without_observation  distinguish intact zero-request listing skips from evidence
  _recorded_rub_delta          recognize a typed, same-item RUB price disagreement
  main          report blockers, incomplete evidence, or the observed healthy comparison
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import live_matrix

USAGE = (
    "usage: uv run --offline --frozen --no-sync python scripts/release_matrix_diff.py "
    "--previous-tag vVERSION [--only source,...]"
)
REGRESSION, INCOMPLETE, INVALID = 1, 2, 4
FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "protocol.allow=never", *args],
        cwd=root,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=5,
    )
    return result.stdout.strip()


def _revision(root: Path, ref: str) -> tuple[str, str]:
    sha = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if not FULL_SHA.fullmatch(sha):
        raise ValueError("invalid commit")
    project = tomllib.loads(_git(root, "show", f"{sha}:pyproject.toml")).get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not re.fullmatch(live_matrix.VERSION_PATTERN, version):
        raise ValueError("invalid package version")
    return sha, version


def _history_at(
    root: Path, rows: list[dict[str, Any]], revision: tuple[str, str], sources: set[str]
) -> dict[str, list[dict[str, Any]]]:
    sha, version = revision
    prefix_ok = {sha: True}
    chronological: dict[str, list[tuple[dt.datetime, dict[str, Any]]]] = {}
    for row in rows:
        source, recorded = row.get("source"), row.get("commit")
        if not isinstance(source, str) or source not in sources or row.get("package_version") != version:
            continue
        if not isinstance(recorded, str) or not re.fullmatch(live_matrix.COMMIT_PATTERN, recorded):
            continue
        recorded = recorded.lower()
        if not sha.startswith(recorded):
            continue
        if recorded not in prefix_ok:
            # Compare an unambiguous Git object, not an arbitrary common prefix or ref.
            prefix_ok[recorded] = _git(root, "rev-parse", f"--disambiguate={recorded}") == sha
        if not prefix_ok[recorded]:
            continue
        run_id = row.get("run_id")
        if not isinstance(run_id, str):
            raise ValueError("invalid run timestamp")
        when = dt.datetime.fromisoformat(run_id)
        if when.tzinfo is None:
            raise ValueError("invalid run timestamp")
        chronological.setdefault(source, []).append((when, row))
    return {
        source: [row for _, row in sorted(waves, key=lambda pair: pair[0])] for source, waves in chronological.items()
    }


def _skipped_without_observation(row: dict[str, Any]) -> bool:
    """Recognize a whole-source skip, not a partially observed or malformed pair."""
    listing, code = row.get("listing"), row.get("error_code")
    return (
        isinstance(listing, dict)
        and isinstance(code, str)
        and code in live_matrix.SKIPPED
        and row.get("state") == listing.get("state") == "inconclusive"
        and listing.get("error_code") == code
        and all(type(listing.get(key)) is int and listing[key] == 0 for key in ("items", "priced", "requests"))
        and "card" in row
        and row["card"] is None
        and row.get("listing_card_delta") is None
    )


def _recorded_rub_delta(source: str, row: dict[str, Any]) -> bool:
    """Read only the producer's exact same-item RUB delta schema; never print the amounts."""
    from mcp_core.sources import BY_NAME

    spec = BY_NAME.get(source)
    if spec is None or spec.currency != "rub":
        return False
    delta = row.get("listing_card_delta")
    if not isinstance(delta, dict) or set(delta) != {"listing_rub", "card_rub"}:
        return False
    listing, card = delta["listing_rub"], delta["card_rub"]
    return type(listing) is int and type(card) is int and min(listing, card) > 0 and listing != card


def _classify(source: str, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> int:
    latest = next((row for row in reversed(after) if not _skipped_without_observation(row)), None)
    if latest is None or not live_matrix._measured(latest):
        print(f"{source}: pending; incomplete candidate evidence")
        return INCOMPLETE
    if latest is not after[-1]:
        print(f"{source}: later zero-request skip did not replace candidate evidence")
    current = latest["state"]
    if current == "healthy" and _recorded_rub_delta(source, latest):
        print(
            f"{source}: note; recorded RUB prices differ for the same item; reconcile displayed prices before release"
        )
    measured_before = [row["state"] for row in before if live_matrix._measured(row)]
    if current == "drift" and "healthy" in measured_before:
        print(f"{source}: BLOCK; previous tag was healthy, candidate drift")
        return REGRESSION
    old = next((state for state in reversed(measured_before) if state in ("healthy", "drift")), None)
    if current == "healthy" and old is not None:
        print(f"{source}: observed {old} on previous tag, healthy on candidate")
        return 0
    if current in ("refused", "needs_human", "inconclusive"):
        print(f"{source}: pending; candidate {current}; follow AGENTS.md retry and previous-tag comparison")
    elif old is None:
        print(f"{source}: pending; incomplete previous-tag evidence")
    else:
        print(f"{source}: pending; candidate drift; requires review")
    return INCOMPLETE


def main(argv: list[str], root: Path = live_matrix.REPO_ROOT) -> int:
    if argv in (["--help"], ["-h"]):
        print(USAGE)
        print("Exit codes: 0 observed healthy comparison, 1 regression, 2 pending evidence, 4 invalid input or setup.")
        print("A healthy comparison does not replace checking displayed prices before release.")
        return 0
    if (
        len(argv) not in (2, 4)
        or argv[0] != "--previous-tag"
        or not re.fullmatch("v" + live_matrix.VERSION_PATTERN, argv[1])
        or (len(argv) == 4 and argv[2] != "--only")
    ):
        print(USAGE, file=sys.stderr)
        return INVALID
    try:
        sources = set(live_matrix.select_cases(argv[2:]))
        previous = _revision(root, f"refs/tags/{argv[1]}")
        candidate = _revision(root, "HEAD")
        if previous[1] != argv[1][1:] or previous[0] == candidate[0]:
            raise ValueError("invalid previous tag")
    except ModuleNotFoundError as exc:
        if exc.name not in {"mcp_core", "mcp_core.sources"}:
            raise
        print(
            "release matrix diff: workspace packages are missing. Run `uv sync --frozen --all-packages`, "
            "then use `uv run --offline --frozen --no-sync`.",
            file=sys.stderr,
        )
        return INVALID
    except (ValueError, OSError, subprocess.SubprocessError):
        print("release matrix diff: invalid selection, previous tag or candidate metadata", file=sys.stderr)
        return INVALID
    try:
        rows = live_matrix._history(root)
        before = _history_at(root, rows, previous, sources)
        after = _history_at(root, rows, candidate, sources)
    except (ValueError, OSError, subprocess.SubprocessError):
        print("release matrix diff: invalid history or unresolved history revisions", file=sys.stderr)
        return INVALID
    if any(
        len(row["commit"]) < len(revision[0])
        for revision, by_source in ((previous, before), (candidate, after))
        for observations in by_source.values()
        for row in observations
    ):
        print("note; historical short commit IDs do not establish checkout cleanliness")
    print(f"previous tag {argv[1]} {previous[0]}; candidate {candidate[1]} {candidate[0]}")
    results = {_classify(source, before.get(source, []), after.get(source, [])) for source in sorted(sources)}
    if REGRESSION in results:
        return REGRESSION
    return INCOMPLETE if INCOMPLETE in results else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
