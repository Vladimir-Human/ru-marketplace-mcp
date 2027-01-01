"""Offline release check on real temporary Git tags and synthetic matrix rows.

START_MODULE_CONTRACT
PURPOSE: Check release comparisons, including observations produced by the matrix itself.
SCOPE: Temporary histories, offline marketplace doubles and local Git metadata only.
DEPENDS: live_budget, live_check, release_matrix_diff, test_live_matrix; pytest; Git; stdlib.
LINKS: M-RELEASE-MATRIX-DIFF, M-LIVE-MATRIX, R-LIVE-MATRIX.release_diff, R-LIVE-MATRIX.snapshot,
       R-LIVE-MATRIX.probes, R-LIVE-MATRIX.whitelist, R-LIVE-MATRIX.delta.
START_MODULE_MAP
  ReleaseRepo              isolated revisions, history and release CLI
  release_repo             per-test copies of a module-local Git history
  _observation             synthetic measurement at a specific revision
  test_matrix_*            classification of rows from the offline matrix CLI
  _record_candidate_history  candidate observations and skipped probes
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import live_budget
import live_check
import release_matrix_diff
from test_live_matrix import LEAK, PRIVATE_PATH, MatrixEdges, _history_row, _native_card, _native_listing
from test_live_matrix import matrix_edges as matrix_edges

_REAL_COMMIT = release_matrix_diff.live_matrix._commit
PRICE_REVIEW = "note; recorded RUB prices differ for the same item; reconcile displayed prices before release"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout.strip()


class ReleaseRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        _git(root, "init", "-q")
        (root / "pyproject.toml").write_text('[project]\nversion = "3.0.2"\n', encoding="utf-8")
        _git(root, "add", "pyproject.toml")
        _git(root, "commit", "-qm", "old release")
        _git(root, "tag", "-am", "old release", "v3.0.2")
        self.old = _git(root, "rev-parse", "HEAD")
        _git(root, "commit", "--allow-empty", "-qm", "another build with the same version")
        self.untagged = _git(root, "rev-parse", "HEAD")
        _git(root, "commit", "--allow-empty", "-qm", "candidate not yet version-bumped")
        self.new = _git(root, "rev-parse", "HEAD")

    def rows(self, *rows: dict[str, Any]) -> None:
        path = self.root / ".live-history.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def run(self, *sources: str) -> int:
        args = ["--previous-tag", "v3.0.2"]
        if sources:
            args += ["--only", ",".join(sources)]
        path = self.root / ".live-history.jsonl"
        before = path.read_bytes() if path.exists() else None
        rc = release_matrix_diff.main(args, self.root)
        assert (path.read_bytes() if path.exists() else None) == before
        assert _git(self.root, "rev-parse", "HEAD") == self.new
        assert not (self.root / ".live-budget.json").exists()
        return rc


@pytest.fixture(scope="module")
def _release_template(tmp_path_factory: pytest.TempPathFactory) -> ReleaseRepo:
    return ReleaseRepo(tmp_path_factory.mktemp("release-template"))


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _release_template: ReleaseRepo) -> ReleaseRepo:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("offline release check attempted marketplace, Chrome, budget or network")

    monkeypatch.setattr(live_budget, "install", forbidden)
    monkeypatch.setattr(live_check, "_preflight", forbidden)
    monkeypatch.setattr(live_check, "_call_tool", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)

    # Copy the full .git directory so each test can change tags and commits independently.
    shutil.copytree(_release_template.root, tmp_path, dirs_exist_ok=True)
    repo = copy.copy(_release_template)
    repo.root = tmp_path
    return repo


def _observation(
    revision: str, day: int, state: str = "healthy", *, source: str = "nix", version: str = "3.0.2"
) -> dict[str, Any]:
    row = _history_row(
        source,
        version=version,
        run_id=f"2026-12-{day:02d}T19:20:00.000000Z",
        state=state,
        priced=int(state == "healthy"),
    )
    row["commit"] = revision
    if state != "healthy":
        row["card"] = None
    if state == "needs_human":
        row["error_code"] = row["listing"]["error_code"] = "challenge_required"
    return row


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_regression_uses_the_tag_not_another_build_or_later_challenge(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    release_repo.rows(
        _observation(release_repo.old[:7], 12),
        _observation(release_repo.old, 13, "needs_human"),
        _observation(release_repo.untagged[:8], 14, "drift"),
        _observation(release_repo.new, 15, "drift"),
    )
    assert release_repo.run("nix", "dns") == 1
    output = capsys.readouterr().out
    assert f"previous tag v3.0.2 {release_repo.old}; candidate 3.0.2 {release_repo.new}" in output
    assert "nix: BLOCK; previous tag was healthy, candidate drift" in output
    assert "dns: pending; incomplete candidate evidence" in output
    assert release_repo.untagged not in output


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_healthy_comparison_uses_separate_waves_and_exact_candidate(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    release_repo.rows(
        _observation(release_repo.old, 12, "drift"),
        _observation(release_repo.old[:7], 13, source="dns"),
        _observation(release_repo.new[:8], 15),
        _observation(release_repo.new, 16, source="dns"),
        _observation(release_repo.untagged, 17, "needs_human"),
    )
    assert release_repo.run("nix", "dns") == 0
    out = capsys.readouterr().out
    assert "nix: observed drift on previous tag, healthy on candidate" in out
    assert "dns: observed healthy on previous tag, healthy on candidate" in out


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize("listing, card", [(91728364, 86745321), (86745321, 91728364)])
def test_healthy_candidate_surfaces_recorded_rub_disagreement_without_changing_verdict(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], listing: int, card: int
) -> None:
    prior = _observation(release_repo.old, 12)
    candidate = _observation(release_repo.new, 15)
    candidate["listing_card_delta"] = {"listing_rub": listing, "card_rub": card}
    candidate["source_url"] = PRIVATE_PATH
    release_repo.rows(prior, candidate)

    assert release_repo.run("nix") == 0
    captured = capsys.readouterr()
    assert "nix: observed healthy on previous tag, healthy on candidate" in captured.out
    assert captured.out.splitlines().count(f"nix: {PRICE_REVIEW}") == 1
    assert all(secret not in captured.out + captured.err for secret in (PRIVATE_PATH, str(listing), str(card)))


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    ("source", "delta"),
    [
        ("nix", None),
        ("nix", {}),
        ("nix", {"listing_rub": 10, "card_rub": 10}),
        ("nix", {"listing_rub": True, "card_rub": 10}),
        ("nix", {"listing_rub": 10, "card_rub": 12.5}),
        ("nix", {"listing_rub": 0, "card_rub": 10}),
        ("nix", {"listing_rub": 10, "card_rub": -5}),
        ("nix", {"listing_rub": LEAK, "card_rub": 10}),
        ("nix", {"listing_rub": 10, "card_rub": 11, "url": PRIVATE_PATH}),
        ("nix", {"listing_native": 10, "card_native": 11}),
        ("taobao", {"listing_rub": 10, "card_rub": 11}),
    ],
)
def test_price_review_ignores_malformed_equal_foreign_and_previous_only_deltas(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], source: str, delta: Any
) -> None:
    prior = _observation(release_repo.old, 12, source=source)
    prior["listing_card_delta"] = {"listing_rub": 1001, "card_rub": 1000}
    candidate = _observation(release_repo.new, 15, source=source)
    candidate["listing_card_delta"] = delta
    release_repo.rows(prior, candidate)

    assert release_repo.run(source) == 0
    captured = capsys.readouterr()
    assert PRICE_REVIEW not in captured.out + captured.err
    assert all(secret not in captured.out + captured.err for secret in (LEAK, PRIVATE_PATH))


@pytest.mark.parametrize(
    "case", ["wrong-previous-sha", "wrong-candidate-sha", "wrong-version", "listing-only", "challenge", "both-failed"]
)
@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_missing_or_unverified_comparison_never_clears(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    prior = _observation(release_repo.old, 12)
    candidate = _observation(release_repo.new, 15)
    extra = []
    if case == "wrong-previous-sha":
        prior["commit"] = release_repo.untagged
    elif case == "wrong-candidate-sha":
        candidate["commit"] = release_repo.untagged
    elif case == "wrong-version":
        candidate["package_version"] = "3.1.0"
    elif case == "listing-only":
        candidate["card"] = None
    elif case == "challenge":
        extra = [_observation(release_repo.new, 16, "needs_human")]
    elif case == "both-failed":
        prior = _observation(release_repo.old, 12, "needs_human")
        candidate = _observation(release_repo.new, 15, "needs_human")
    # A merged local history may append a later-run row before an earlier-run one.
    release_repo.rows(prior, *extra, candidate)
    assert release_repo.run("nix") == 2
    out = capsys.readouterr().out
    assert "nix: pending;" in out and "BLOCK" not in out
    if case in {"challenge", "both-failed"}:
        assert "follow AGENTS.md retry and previous-tag comparison" in out


@pytest.mark.parametrize("tag", ["v3.0.1", "v3.0.9", "v3.0.2"])
@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_invalid_tag_and_history_fail_without_leaking_fields(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], tag: str
) -> None:
    # One tag is missing, one is real but its committed package version disagrees.
    _git(release_repo.root, "tag", "v3.0.9", release_repo.old)
    row = _observation(release_repo.old, 12)
    row["run_id"] = PRIVATE_PATH
    row["title"] = LEAK
    release_repo.rows(row)
    rc = release_matrix_diff.main(["--previous-tag", tag, "--only", "nix"], release_repo.root)
    assert rc == 4
    out = capsys.readouterr()
    assert out.out == ""
    assert LEAK not in out.err and PRIVATE_PATH not in out.err
    assert "invalid" in out.err


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    "case",
    [
        "state-only-card",
        "missing-card-price-count",
        "boolean-card-price-count",
        "negative-card-price-count",
        "healthy-card-no-price",
        "healthy-listing-no-price",
        "priced-more-than-listed",
        "candidate-state-only-card",
    ],
)
def test_invalid_measurement_cannot_clear_release(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    prior = _observation(release_repo.old, 12)
    candidate = _observation(release_repo.new, 15)
    if case == "state-only-card":
        prior["card"] = {"state": "healthy"}
    elif case == "missing-card-price-count":
        del prior["card"]["priced"]
    elif case == "boolean-card-price-count":
        prior["card"]["priced"] = True
    elif case == "negative-card-price-count":
        prior["card"]["priced"] = -1
    elif case == "healthy-card-no-price":
        prior["card"]["priced"] = 0
    elif case == "healthy-listing-no-price":
        prior["listing"]["priced"] = 0
    elif case == "priced-more-than-listed":
        prior["listing"]["priced"] = prior["listing"]["items"] + 1
    elif case == "candidate-state-only-card":
        candidate["card"] = {"state": "healthy"}
    release_repo.rows(prior, candidate)
    assert release_repo.run("nix") == 2
    assert "nix: pending; incomplete" in capsys.readouterr().out


@pytest.mark.req("R-LIVE-MATRIX.snapshot", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize("short", ["previous", "candidate", "none"])
def test_only_matched_short_revisions_get_a_cleanliness_caveat(
    release_repo: ReleaseRepo, capsys: pytest.CaptureFixture[str], short: str
) -> None:
    previous = release_repo.old[:8] if short == "previous" else release_repo.old
    candidate = release_repo.new[:8] if short == "candidate" else release_repo.new
    release_repo.rows(
        _observation(previous, 12), _observation(candidate, 15), _observation(release_repo.untagged[:8], 16)
    )
    assert release_repo.run("nix") == 0
    message = "note; historical short commit IDs do not establish checkout cleanliness"
    assert capsys.readouterr().out.splitlines().count(message) == int(short != "none")


@pytest.mark.req("R-LIVE-MATRIX.snapshot")
def test_lost_binding_stays_lost_for_later_sources(matrix_edges: MatrixEdges, monkeypatch: pytest.MonkeyPatch) -> None:
    edge = matrix_edges
    clean = edge.matrix.Snapshot("f" * 40, ())
    restored = False

    async def call(module: str, tool: str, kwargs: dict[str, Any]) -> Any:
        nonlocal restored
        result = await edge.call(module, tool, kwargs)
        if len(edge.calls) == 1:
            monkeypatch.setattr(edge.matrix, "_commit", lambda: None)
        else:
            restored = True
            monkeypatch.setattr(edge.matrix, "_commit", lambda: clean)
        return result

    monkeypatch.setattr(edge.matrix, "_commit", lambda: clean)
    monkeypatch.setattr(live_check, "_call_tool", call)
    assert edge.run("--only", "dns,nix") == 0
    assert restored and [row["commit"] for row in edge.rows()] == [None, None]
    assert [row["state"] for row in edge.rows()] == ["healthy", "healthy"]


@pytest.mark.req("R-LIVE-MATRIX.snapshot", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    "edit",
    [
        "clean",
        "unstaged",
        "staged",
        "untracked",
        "restore-in-preflight",
        "restore-before-listing",
        "restore-in-card",
        "change-in-card",
        "restore-within-card",
        "switch-commit",
    ],
)
def test_observation_binds_only_to_a_stable_clean_checkout(
    matrix_edges: MatrixEdges, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], edit: str
) -> None:
    edge = matrix_edges
    root = edge.root
    repo = ReleaseRepo(root)
    parser = root / "private-parser.py"
    original = "# committed parser\n"
    parser.write_text(original, encoding="utf-8")
    (root / ".gitignore").write_text(".live-*\nledger*.json\n", encoding="utf-8")
    _git(root, "add", ".gitignore", parser.name)
    _git(root, "commit", "-qm", "candidate with ignored local history")
    repo.new = _git(root, "rev-parse", "HEAD")
    edge.version = "3.0.2"
    monkeypatch.setattr(edge.matrix, "_commit", _REAL_COMMIT)
    repo.rows(_observation(repo.old, 12))
    scratch = root / "private-helper.py"

    def replace_parser() -> None:
        parser.write_text("# local change\n", encoding="utf-8")

    if edit in {"unstaged", "staged", "restore-in-preflight"}:
        replace_parser()
        if edit == "staged":
            _git(root, "add", parser.name)
    elif edit == "untracked":
        scratch.write_text("# local import\n", encoding="utf-8")

    async def preflight() -> bool:
        if edit == "restore-in-preflight":
            parser.write_text(original, encoding="utf-8")
        elif edit == "restore-before-listing":
            replace_parser()
        return await edge.preflight()

    async def call(module: str, tool: str, kwargs: dict[str, Any]) -> Any:
        _, kind = edge.by_tool[module, tool]
        if kind == "listing":
            if edit == "restore-before-listing":
                parser.write_text(original, encoding="utf-8")
            elif edit == "restore-in-card":
                replace_parser()
        elif edit == "restore-in-card":
            parser.write_text(original, encoding="utf-8")
        elif edit == "change-in-card":
            replace_parser()
        elif edit == "restore-within-card":
            modified = parser.stat().st_mtime_ns + 2_000_000_000
            replace_parser()
            parser.write_text(original, encoding="utf-8")
            os.utime(parser, ns=(modified, modified))  # Deterministic even on a coarse filesystem.
        elif edit == "switch-commit":
            _git(root, "checkout", "-q", "--detach", repo.untagged)
        return await edge.call(module, tool, kwargs)

    monkeypatch.setattr(live_check, "_preflight", preflight)
    monkeypatch.setattr(live_check, "_call_tool", call)
    assert edge.run("--only", "nix") == 0
    assert [kind for _, kind, _ in edge.calls] == ["listing", "card"]
    if edit == "switch-commit":
        _git(root, "checkout", "-q", "--detach", repo.new)
    elif edit == "untracked":
        scratch.unlink()
    else:
        _git(root, "restore", "--staged", "--worktree", "--", parser.name)
    assert _git(root, "status", "--porcelain") == ""
    row = edge.rows()[-1]
    assert row["state"] == "healthy" and row["card"]["requests"] == 1
    assert set(row) == set(_history_row("nix"))
    observed = repo.run("nix")
    output = capsys.readouterr()
    for private in (parser.name, scratch.name, str(root)):
        assert private not in output.out + output.err + json.dumps(row)
    if edit == "clean":
        assert observed == 0 and row["commit"] == repo.new
    else:
        assert observed == 2, (edit, row["commit"], observed)
        assert row["commit"] is None
        assert "nix: pending; incomplete candidate evidence" in output.out


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_matrix_generated_card_counts_are_valid_release_evidence(
    matrix_edges: MatrixEdges, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edge = matrix_edges
    repo = ReleaseRepo(edge.root)
    edge.version = "3.0.2"
    edge.costs["nix", "card"] = 0  # A genuine cached result can send no requests.
    monkeypatch.setattr(
        edge.matrix, "_commit", lambda: edge.matrix.Snapshot(_git(edge.root, "rev-parse", "--short", "HEAD"), ())
    )
    for revision in (repo.old, repo.new):
        _git(edge.root, "checkout", "--quiet", "--detach", revision)
        assert edge.run("--only", "nix") == 0
    rows = edge.rows()
    assert len(rows) == 2
    assert [row["card"]["priced"] for row in rows] == [1, 1]
    assert [row["card"]["requests"] for row in rows] == [0, 0]
    assert repo.run("nix") == 0
    assert "nix: observed healthy on previous tag, healthy on candidate" in capsys.readouterr().out


# START_BLOCK_MATRIX_EVIDENCE
@pytest.mark.req("R-LIVE-MATRIX.probes", "R-LIVE-MATRIX.whitelist", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize("source", ["lavka", "yandex_eda"])
@pytest.mark.parametrize("partial", [True, False], ids=["shape-drift", "info-only"])
def test_matrix_priced_sibling_does_not_hide_listing_drift(
    matrix_edges: MatrixEdges, capsys: pytest.CaptureFixture[str], source: str, partial: bool
) -> None:
    edge = matrix_edges
    listing, card = _native_listing(source), _native_card(source)
    if source == "yandex_eda":
        listing["items"][0].update(card_handle="store/101", place_slug="store")
        card["place_slug"] = "store"
    warnings = [f"info:context: {LEAK}"]
    if partial:
        warnings.append(f"shape_drift: {LEAK}")
    listing["_meta"] = {"healthy": not partial, "warnings": warnings}
    edge.results[source, "listing"] = listing
    edge.results[source, "card"] = card

    assert edge.run("--only", source) == 0
    (row,) = edge.rows()
    verdict = release_matrix_diff._classify(source, [_history_row(source)], [row])
    captured = capsys.readouterr()
    assert LEAK not in captured.out + captured.err + json.dumps(row, ensure_ascii=False)
    assert row["listing"]["items"] == row["listing"]["priced"] == row["card"]["priced"] == 1
    assert row["card"]["state"] == "healthy" and len(edge.calls) == 2
    assert json.loads((edge.root / ".live-ids.json").read_text(encoding="utf-8"))[source] == ["101"]
    state, code = ("drift", "parser_drift") if partial else ("healthy", None)
    assert row["state"] == row["listing"]["state"] == state
    assert row["error_code"] == row["listing"]["error_code"] == code
    assert verdict == (1 if partial else 0)


@pytest.mark.req("R-LIVE-MATRIX.delta", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    "listing_currency,card_currency,expected",
    [
        ("USD", "RUB", None),
        ("RUR", "USD", None),
        ("USD", "USD", None),
        ("RUB", "RUR", {"listing_rub": 1000, "card_rub": 1050}),
    ],
)
def test_matrix_yandex_delta_respects_both_offer_currencies(
    matrix_edges: MatrixEdges,
    capsys: pytest.CaptureFixture[str],
    listing_currency: str,
    card_currency: str,
    expected: dict[str, int] | None,
) -> None:
    edge = matrix_edges
    source = "yandex_market"
    listing, card = _native_listing(source), _native_card(source, 1050)
    listing["items"][0].update(sku_id="99", currency=listing_currency)
    card.update(sku_id="99", currency=card_currency)
    edge.results[source, "listing"] = listing
    edge.results[source, "card"] = card

    assert edge.run("--only", source) == 0
    (row,) = edge.rows()
    assert row["state"] == "healthy" and len(edge.calls) == 2
    assert row["listing"]["priced"] == row["card"]["priced"] == 1
    assert row["listing_card_delta"] == expected
    assert release_matrix_diff._classify(source, [_history_row(source)], [row]) == 0
    output = capsys.readouterr().out
    assert ("; price_delta=yes" in output) is (expected is not None)
    assert (PRICE_REVIEW in output) is (expected is not None)


@pytest.mark.req("R-LIVE-MATRIX.delta", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    "source,quote_field",
    [("compday", "price_cash_rub"), ("priceru", "min_price_rub"), ("uteka", "min_price_rub")],
)
@pytest.mark.parametrize(
    "card_price,card_quote,expected",
    [
        (1250, 1000, None),
        (1000, 900, {"listing_rub": 1000, "card_rub": 900}),
        (1250, None, None),
        (None, 900, {"listing_rub": 1000, "card_rub": 900}),
    ],
    ids=["same-quote", "changed-quote", "no-quote", "no-regular-or-concrete-price"],
)
def test_matrix_delta_compares_cash_or_minimum_quotes_without_repricing_health(
    matrix_edges: MatrixEdges,
    capsys: pytest.CaptureFixture[str],
    source: str,
    quote_field: str,
    card_price: int | None,
    card_quote: int | None,
    expected: dict[str, int] | None,
) -> None:
    edge = matrix_edges
    listing = _native_listing(source, (1000,))
    listing["items"][0]["price_rub"] = None
    card = _native_card(source, card_price)
    card[quote_field] = card_quote
    edge.results[source, "listing"] = listing
    edge.results[source, "card"] = card

    assert edge.run("--only", source) == 0
    (row,) = edge.rows()
    healthy = card_price is not None
    assert len(edge.calls) == 2 and row["listing"]["priced"] == 1
    assert row["card"]["priced"] == int(healthy)
    assert row["state"] == row["card"]["state"] == ("healthy" if healthy else "drift")
    assert row["listing_card_delta"] == expected
    assert release_matrix_diff._classify(source, [_history_row(source)], [row]) == (0 if healthy else 1)
    output = capsys.readouterr().out
    assert ("; price_delta=yes" in output) is (expected is not None)
    assert (PRICE_REVIEW in output) is (healthy and expected is not None)


# END_BLOCK_MATRIX_EVIDENCE
def _record_candidate_history(
    edge: MatrixEdges, monkeypatch: pytest.MonkeyPatch, *, measured_candidate: bool = True
) -> ReleaseRepo:
    repo = ReleaseRepo(edge.root)
    edge.version = "3.0.2"
    monkeypatch.setattr(
        edge.matrix, "_commit", lambda: edge.matrix.Snapshot(_git(edge.root, "rev-parse", "--short", "HEAD"), ())
    )
    for revision in (repo.old, repo.new):
        _git(edge.root, "checkout", "--quiet", "--detach", revision)
        if revision == repo.old or measured_candidate:
            assert edge.run("--only", "nix") == 0
    return repo


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize("skip", ["budget_skipped", "retry_after_skipped"])
@pytest.mark.parametrize("measured_candidate", [True, False], ids=["measured-then-skipped", "only-skip"])
def test_zero_request_skip_keeps_only_existing_candidate_evidence(
    matrix_edges: MatrixEdges,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    skip: str,
    measured_candidate: bool,
) -> None:
    edge = matrix_edges
    repo = _record_candidate_history(edge, monkeypatch, measured_candidate=measured_candidate)
    if measured_candidate:
        observed = edge.rows()[-1]
        assert observed["state"] == "healthy"
        assert observed["listing"]["requests"] == observed["card"]["requests"] == 1
        assert repo.run("nix") == 0
    if skip == "budget_skipped":
        edge.seed_ledger(["nix"] * 7)
    else:
        pause = {"until": time.time() + 1200, "until_utc": "2026-12-15 23:59:00", "code": "rate_limited"}
        (edge.root / "ledger-pauses.json").write_text(json.dumps({"pauses": {"nix": pause}}), encoding="utf-8")
    calls, ledger = list(edge.calls), (edge.root / "ledger.json").read_bytes()
    assert edge.run("--only", "nix") == 0
    assert edge.calls == calls
    assert (edge.root / "ledger.json").read_bytes() == ledger
    last = edge.rows()[-1]
    assert last["error_code"] == skip and last["listing"]["requests"] == 0 and last["card"] is None
    assert last["commit"] == _git(edge.root, "rev-parse", "--short", "HEAD")
    capsys.readouterr()
    assert repo.run("nix") == (0 if measured_candidate else 2)
    output = capsys.readouterr().out
    if measured_candidate:
        assert "nix: observed healthy on previous tag, healthy on candidate" in output
    else:
        assert "nix: pending; incomplete candidate evidence" in output


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize(
    ("case", "expected", "line"),
    [
        ("listing-challenge", 2, "pending; candidate needs_human"),
        ("card-refusal", 2, "pending; candidate refused"),
        ("card-drift", 1, "BLOCK; previous tag was healthy, candidate drift"),
        ("card-budget-skip", 2, "pending; incomplete candidate evidence"),
        ("listing-exhausted-after-request", 2, "pending; incomplete candidate evidence"),
        ("malformed-measured-card", 2, "pending; incomplete candidate evidence"),
    ],
)
def test_later_skip_cannot_hide_candidate_outcome_or_partial_pair(
    matrix_edges: MatrixEdges,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    expected: int,
    line: str,
) -> None:
    edge = matrix_edges
    repo = _record_candidate_history(edge, monkeypatch)
    if case == "listing-challenge":
        edge.results["nix", "listing"] = {"error": "challenge_required"}
    elif case == "card-refusal":
        edge.results["nix", "card"] = {"error": "permission_denied"}
    elif case == "card-drift":
        edge.results["nix", "card"] = _native_card("nix", None)
    elif case == "card-budget-skip":
        edge.seed_ledger(["nix"] * 6)
    elif case == "listing-exhausted-after-request":
        edge.results["nix", "listing"] = live_budget.BudgetExhausted("synthetic guard after one request")

    assert edge.run("--only", "nix") == 0
    rows = edge.rows()
    newest = rows[-1]
    assert newest["listing"]["requests"] == 1
    if case == "malformed-measured-card":
        del newest["card"]["priced"]
        edge.seed_history(rows)
    elif case == "listing-exhausted-after-request":
        assert newest["error_code"] == "budget_skipped" and newest["card"] is None
    elif case == "card-budget-skip":
        assert newest["card"]["error_code"] == "budget_skipped"

    edge.seed_ledger(["nix"] * 7)
    calls = list(edge.calls)
    assert edge.run("--only", "nix") == 0
    assert edge.calls == calls
    capsys.readouterr()
    assert repo.run("nix") == expected
    assert f"nix: {line}" in capsys.readouterr().out


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_clean_python_reports_missing_workspace_instead_of_regression() -> None:
    script = Path(release_matrix_diff.__file__).resolve()
    result = subprocess.run(
        [sys.executable, "-E", "-S", "-B", str(script), "--previous-tag", "v3.0.2", "--only", "nix"],
        cwd=script.parent.parent,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 4, result.stderr
    assert result.stdout == "" and "Traceback" not in result.stderr
    assert "workspace packages" in result.stderr
    assert "uv sync --frozen --all-packages" in result.stderr
    assert "uv run --offline --frozen --no-sync" in result.stderr


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
def test_missing_installed_registry_is_workspace_setup_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing_registry(*args: Any) -> None:
        raise ModuleNotFoundError(name="mcp_core.sources")

    monkeypatch.setattr(release_matrix_diff.live_matrix, "select_cases", missing_registry)
    assert release_matrix_diff.main(["--previous-tag", "v3.0.2"]) == 4
    assert "workspace packages" in capsys.readouterr().err


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.release_diff")
@pytest.mark.parametrize("error", [ModuleNotFoundError(name="unrelated_dependency"), RuntimeError("unexpected fault")])
def test_actual_runtime_errors_are_not_reported_as_workspace_setup(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*args: Any) -> None:
        raise error

    monkeypatch.setattr(release_matrix_diff.live_matrix, "select_cases", fail)
    with pytest.raises(type(error)) as caught:
        release_matrix_diff.main(["--previous-tag", "v3.0.2"])
    assert caught.value is error
