"""Operator dispatch against an isolated checkout with no real browser."""
# START_MODULE_CONTRACT
# PURPOSE: Prove explicit consent, scope filters, preview ordering and safe CLI diagnostics.
# SCOPE: Main entrypoint, local artifact paths and simulated process availability.
# DEPENDS: pytest; marketplace_connector.cli; mcp_core.lifecycle,transport.cleanup.
# LINKS: M-CLI-CLEANUP; R-MANAGED-LIFECYCLE.
# END_MODULE_CONTRACT

from __future__ import annotations

import json
import os
import time

import pytest
from marketplace_connector import cli
from mcp_core.transport import cdp_port


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    from mcp_core import lifecycle
    from mcp_core.transport import cleanup

    profile = tmp_path / "Chrome-Scraping"
    profile.mkdir()
    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(profile))
    monkeypatch.setenv("CHROME_CDP_HOST", "127.0.0.1")
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: profile)
    monkeypatch.setattr(cleanup, "_checkout", lambda: tmp_path)
    monkeypatch.setattr(cleanup, "_temp_root", lambda: tmp_path)
    monkeypatch.setattr(lifecycle, "pid_exists", lambda pid: False)
    lock = tmp_path / ".live-budget.json.lock"
    lock.write_bytes(b"43210\n")
    old = time.time() - 864000
    os.utime(lock, (old, old))
    return lock


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
def test_help_lists_both_new_commands(capsys):
    assert cli.main(["help"]) == 0
    text = capsys.readouterr().out
    assert "marketplace-mcp browser stop" in text and "marketplace-mcp cleanup" in text


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup", "R-MANAGED-LIFECYCLE.diagnostics")
@pytest.mark.parametrize(
    "argv", [["cleanup"], ["cleanup", "--dry-run"], ["cleanup", "--artifacts"], ["doctor", "--cleanup"]]
)
def test_dry_run_is_the_default_even_via_doctor(checkout, capsys, argv):
    assert cli.main(argv) == 0
    output = capsys.readouterr().out
    assert "dry-run" in output and "stale" in output and "lock" in output
    assert str(checkout.parent) not in output and checkout.exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
def test_only_explicit_artifact_apply_mutates_and_preview_comes_first(monkeypatch, checkout, capsys):
    assert cli.main(["cleanup", "--apply", "--processes"]) == 0
    assert checkout.exists()
    capsys.readouterr()
    unlink = type(checkout).unlink
    observed = []

    def watched(path, *args, **kwargs):
        if path == checkout:
            observed.append(capsys.readouterr().out)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(type(checkout), "unlink", watched)
    assert cli.main(["cleanup", "--apply", "--artifacts"]) == 0
    assert not checkout.exists() and len(observed) == 1 and "lock" in observed[0]
    assert "removed" in capsys.readouterr().out


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
@pytest.mark.parametrize(
    "argv",
    [
        ["cleanup", "--apply", "--dry-run"],
        ["cleanup", "--app"],
        ["cleanup", "--apply", "--path", "other"],
        ["cleanup", "--apply", "--audit-days", "-1"],
        ["cleanup", "--apply", "--eval-days", "0"],
        ["doctor", "--cleanup", "--apply"],
        ["browser", "stop", "--pid", "123"],
        ["browser", "stop", "--timeout", "nan"],
        ["browser", "stop", "--timeout", "inf"],
    ],
)
def test_no_ambiguous_consent_or_unbounded_input(checkout, argv, capsys):
    assert cli.main(argv) == 2
    assert checkout.exists() and capsys.readouterr().err


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
def test_browser_stop_rejects_a_port_file_without_a_launch_record(checkout, capsys):
    profile = checkout.parent / "Chrome-Scraping"
    assert cdp_port.write_persisted_port(profile, 9222, pid=12345)
    assert cli.main(["browser", "stop"]) == 1
    output = capsys.readouterr()
    assert "unmanaged" in output.out + output.err
    assert cdp_port.read_persisted_port(profile) == 9222 and checkout.exists()
    assert cli.main(["cleanup", "--processes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["browser"]["owned"] is False


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
def test_stop_is_a_known_verb_but_does_not_trust_remote_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(tmp_path))
    monkeypatch.setenv("CHROME_CDP_HOST", "remote.invalid")
    assert cli.main(["browser", "stop"]) == 1
    assert "remote" in capsys.readouterr().err.lower() and not list(tmp_path.iterdir())
