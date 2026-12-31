"""Operator-facing safety and tri-state checks for the golden shape catalogue."""
# START_MODULE_CONTRACT
# PURPOSE: Require a real offline diff and source-specific approval before a catalogue change.
# SCOPE: Real fixture replay and temporary catalogue copies, typed error injection, no live requests.
# DEPENDS: pytest; stdlib json,re,pathlib; mcp_core.errors,resilience,baseline_catalog; marketplace_connector.cli_baseline.
# LINKS: M-CLI-BASELINE; R-GOLDEN-BASELINES.update; R-GOLDEN-BASELINES.selfcheck; R-GOLDEN-BASELINES.replay.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Read-only validation, intentional decline, approval binding, provenance and transport precedence.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from mcp_core import resilience as R
from mcp_core.errors import ChallengeRequiredError, NotFoundError, RateLimitedError, TransportDownError


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        TransportDownError(status_code=403),
        ChallengeRequiredError("captcha"),
        RateLimitedError("vkusvill", retry_after_s=91),
        NotFoundError("gone"),
    ],
)
async def test_failed_fetch_overrides_even_a_partial_shape(failure: Exception) -> None:
    from marketplace_connector.cli_baseline import run_reviewed_probe

    entry = R.selfcheck_error_entry(failure)
    original = R.selfcheck_result("vkusvill", {"search": entry})

    async def interrupted_probe() -> dict:
        # A parser can have seen a fragment before a fetch fails or the wall is recognized.
        R.validate_items([{}])
        return original

    actual = await run_reviewed_probe("vkusvill", interrupted_probe)
    assert actual == original and actual["status"] == "inconclusive"
    assert actual["checks"]["search"]["reason"] == entry["reason"]


@pytest.mark.req("R-GOLDEN-BASELINES.replay", "R-GOLDEN-BASELINES.update")
def test_offline_validation_and_manual_update_bind_the_reviewed_structural_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marketplace_connector import cli_baseline as cli
    from mcp_core import baseline_catalog as catalog

    # Plant a stale type in an isolated copy. Even a valid fixture pin must not hide this loss.
    data = catalog.load_catalog()
    row = data["sources"]["vkusvill"]
    assert "items[].price_rub" in row["layers"]["search"]
    row["layers"]["search"]["items[].price_rub"] = "str"
    target = tmp_path / "baseline_catalog.json"
    target.write_text(json.dumps(data), encoding="utf-8")
    before = target.read_bytes()
    monkeypatch.setattr(catalog, "CATALOG_PATH", target)
    args = ["--source", "vkusvill"]
    out, err, code = cli.run_baseline_cli(["validate", *args])
    assert code == 1 and "items[].price_rub" in out + err
    diff, err, code = cli.run_baseline_cli(["diff", *args])
    assert code == 1 and not err
    assert "items[].price_rub" in diff and "str" in diff and "price" in diff
    token = re.search(r"--confirm ([a-f0-9]{64})", diff)
    assert token is not None
    assert target.read_bytes() == before
    update = ["update", *args, "--reason", "parser-change"]
    assert cli.run_baseline_cli(update)[2] == 2
    assert cli.run_baseline_cli([*update, "--confirm", "0" * 64])[2] == 2
    assert cli.run_baseline_cli(["update", *args, "--confirm", token[1]])[2] == 2
    assert target.read_bytes() == before
    assert cli.run_baseline_cli([*update, "--confirm", token[1]])[2] == 0
    revised = json.loads(target.read_bytes())["sources"]
    assert revised["vkusvill"]["version"] == row["version"] + 1
    assert revised["vkusvill"]["history"][-1]["reason"] == "parser-change"
    assert revised["vkusvill"]["fixtures"]["search"] == "search_milk.html"
    assert all(revised[k] == v for k, v in data["sources"].items() if k != "vkusvill")
    assert cli.run_baseline_cli(["validate", *args])[2] == 0


@pytest.mark.req("R-GOLDEN-BASELINES.update")
@pytest.mark.parametrize(
    "argv",
    [
        ["update"],
        ["update", "--source", "../private"],
        ["diff", "--source", "compare"],
        ["update", "--source", "ozon", "--reason", "private"],
        ["validate", "--live"],
    ],
)
def test_no_unscoped_live_or_untrusted_inputs(argv: list[str]) -> None:
    from marketplace_connector.cli_baseline import run_baseline_cli

    out, err, code = run_baseline_cli(argv)
    assert code == 2 and err
    assert "private" not in out + err


@pytest.mark.req("R-GOLDEN-BASELINES.update")
def test_corrupt_catalogue_cannot_be_overwritten_or_printed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from marketplace_connector.cli_baseline import run_baseline_cli
    from mcp_core import baseline_catalog as catalog

    target = tmp_path / "bad.json"
    target.write_bytes(b'{"private_material": true}')
    monkeypatch.setattr(catalog, "CATALOG_PATH", target)
    out, err, code = run_baseline_cli(["validate"])
    assert code == 2 and err and "private_material" not in out + err
    assert target.read_bytes() == b'{"private_material": true}'


@pytest.mark.req("R-GOLDEN-BASELINES.update")
def test_rejected_approval_never_takes_a_write_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_core import baseline_catalog as catalog

    data = catalog.load_catalog()
    source = "vkusvill"
    row = data["sources"][source]
    target = tmp_path / "catalog.json"
    target.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(catalog, "CATALOG_PATH", target)
    candidate = {k: row[k] for k in ("fixtures", "layers")}
    candidate["layers"]["search"]["items[].price_rub"] = "str"
    lock = target.with_suffix(".json.pending")
    lock.write_text("a different review", encoding="utf-8")
    with pytest.raises(ValueError, match="approval"):
        catalog.update_source(source, candidate, reason="parser-change", confirm="0" * 64)
    assert lock.read_text(encoding="utf-8") == "a different review"


@pytest.mark.req("R-GOLDEN-BASELINES.update")
def test_ambiguous_source_and_approval_flags_are_refused() -> None:
    from marketplace_connector.cli_baseline import run_baseline_cli

    _, err, code = run_baseline_cli(["update", "--source", "ozon", "--source", "vkusvill", "--reject"])
    assert code == 2 and err
