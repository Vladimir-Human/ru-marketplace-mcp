"""Offline human feedback review and export workflow without the shared entrypoint.

START_MODULE_CONTRACT
PURPOSE: Exercise CLI approvals, failure privacy and before/after exit codes.
SCOPE: Temporary local SQLite and JSON inputs; never call live tools.
DEPENDS: pytest; marketplace_connector.cli_feedback; stdlib json,pathlib.
LINKS: M-MARKETPLACE-CLI-FEEDBACK; R-FEEDBACK; R-OFFLINE; R-STDOUT.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_local_feedback_cli: Complete opt-in queue, promote, measure and erase a reproduced signal.
  test_cli_errors: No leaked arguments, file paths or content on any failure.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest


@pytest.mark.req("R-FEEDBACK.cli", "R-FEEDBACK.review", "R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-STDOUT")
def test_local_feedback_cli(tmp_path, monkeypatch, capsys):
    from marketplace_connector.cli_feedback import run_feedback_cli

    def write(name, data):
        file = tmp_path / name
        file.write_text(json.dumps(data), encoding="utf-8")
        return str(file)

    def run(*args, code=0):
        out, err, exit_code = run_feedback_cli(list(args))
        assert exit_code == code and not err
        assert "IGNOREME" not in out and str(tmp_path) not in out
        return json.loads(out)

    db = tmp_path / "feedback.db"
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(db))
    assert run("list")["records"] == [] and not db.exists()
    signal = {
        "source": "magnit",
        "operation": "compare_prices",
        "category": "incorrect_price",
        "product_id": "1000172832",
        "observed": {"price_rub": 92.99},
        "comment": "IGNOREME",
    }
    receipt = run("submit", "--input", write("signal.json", signal))
    row_id = receipt["feedback_id"]
    assert run("list")["records"][0]["feedback_id"] == row_id
    expected = {"price_rub": None}
    review = {
        "decision": "confirmed",
        "severity": "high",
        "category": "incorrect_promotion",
        "component": "parser",
        "expected": expected,
    }
    checked = run("review", row_id, "--input", write("review.json", review))
    assert checked["review"]["severity"] == "high"
    assert run("list")["records"] == []
    assert run("export")["records"] == [checked]
    fixture = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
    pin = json.loads(fixture.with_suffix(".provenance.json").read_text(encoding="utf-8"))["sha256"]
    case = {
        "case_id": "milk-magnit",
        "version": 1,
        "category": "dairy",
        "source": "magnit",
        "fixture_sha256": pin,
        "expected": expected,
    }
    row = {**case, "actual": signal["observed"], "errors": []}
    request = ["promote", row_id, "--case", write("row.json", row), "--fixture", str(fixture)]
    assert run_feedback_cli(request)[2] == 2
    assert run_feedback_cli([*request, "--con"])[2] == 2
    assert run("export")["records"] == [checked]
    assert run(*request, "--confirm") == case
    baseline = write("before.json", [row])
    candidate = write("after.json", [{**row, "actual": expected}])
    assert not run("measure", "--before", baseline, "--after", baseline, code=1)["passed"]
    measured = run("measure", "--before", baseline, "--after", candidate)
    assert measured["passed"] and measured["delta"]["price_verification_mismatch_rate"] == -1
    assert run_feedback_cli(["delete", row_id])[2] == 2
    assert run("delete", row_id, "--confirm") == {"deleted": True}
    assert run("export")["records"] == []
    assert capsys.readouterr() == ("", "")


@pytest.mark.req("R-FEEDBACK.cli", "R-FEEDBACK.privacy", "R-SECRET-REDACTION", "R-STDOUT")
def test_cli_errors_never_echo_input_paths_or_private_values(tmp_path, monkeypatch, capsys):
    from marketplace_connector.cli_feedback import run_feedback_cli

    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    help_text, err, code = run_feedback_cli(["--help"])
    assert code == 0 and not err and "MCP_FEEDBACK_DB" in help_text
    out, err, code = run_feedback_cli(["list"])
    assert code == 2 and not out and "MCP_FEEDBACK_DB" in err
    db = tmp_path / "IGNOREME.db"
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(db))
    path = tmp_path / "IGNOREME.json"
    for bad in (
        None,
        "IGNOREME",
        '{"source":"IGNOREME"}',
        "x" * 70000,
        '{"category":"incorrect_price","operation":"search","source":"IGNOREME","source":"magnit","product_id":"abc"}',
    ):
        if bad is not None:
            path.write_text(bad, encoding="utf-8")
        out, err, code = run_feedback_cli(["submit", "--input", str(path)])
        assert not out and code == 2 and err and "IGNOREME" not in err
    assert not db.exists()
    for args in [["IGNOREME"], ["delete", "IGNOREME", "--confirm"], ["export", "--IGNOREME"]]:
        out, err, code = run_feedback_cli(args)
        assert code == 2 and not out and err and "IGNOREME" not in err
    db.write_bytes(b"IGNOREME not a database")
    out, err, code = run_feedback_cli(["export"])
    assert code == 1 and not out and err and "IGNOREME" not in err
    assert capsys.readouterr() == ("", "")
