"""Offline command tests: jsdom, isolated manager/user ports, real child and MCP connector."""
# START_MODULE_CONTRACT
# PURPOSE: Verify the opted-in human card command, fail-closed worker input, and no public protocol output.
# SCOPE: Operational test matrix only; no DSH profile, production reader, external endpoint, or credentials.
# DEPENDS: M-DSH-READER; M-DSH-BROWSER; pytest; Node; stdlib.
# LINKS: R-DSH-BROWSER; R-BROWSER-BRIDGE; R-CREDENTIALS; R-LIVE-BUDGET; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_command_contract: Exercise real MCP dispatch under the portable host fixture.
# test_private_worker_requires_its_pipe: A plain CLI invocation has no authority.
# test_grant_only_accepts_an_exact_card: Refuse mixed operations, data fields, or malformed authority.
# END_MODULE_MAP

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-BRIDGE", "R-LIVE-BUDGET", "R-PYATEROCHKA-CONNECTOR.prices")
def test_command_contract() -> None:
    node = shutil.which("node")
    assert node, "Node is required for this offline jsdom contract"
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
    env["MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"] = "not-a-real-browser-provider"
    result = subprocess.run(
        [node, str(ROOT / "scripts/test_dsh_reader_command.mjs")],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1500:]


@pytest.mark.req("R-DSH-BROWSER", "R-STDOUT")
def test_private_worker_requires_its_pipe(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "marketplace_connector.dsh_reader"],
        cwd=tmp_path,
        env={k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ},
        input=b"{}\n",
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (2, b"", b"")


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-BRIDGE", "R-INPUT-TRUST")
def test_grant_only_accepts_an_exact_card() -> None:
    from marketplace_connector.dsh_reader import parse_grant

    status = {
        "provider": "dsh",
        "status": "ready",
        "active_session": False,
        "capabilities": ["navigate", "wait_for_dom", "dom_snapshot", "isolated_context", "manual_handoff"],
    }
    request = {"version": 1, "source": "pyaterochka", "plu": "43512", "reader": status}
    assert parse_grant(request) == ("43512", status)
    for override in (
        {"plu": "012"},
        {"plu": 123},
        {"plu": "12\n"},
        {"plu": "１２３"},
        {"plu": "https://5ka.ru/product/--43512/"},
        {"operation": "search"},
        {"source": "other"},
        {"reader": dict(status, cookies=[])},
        {"reader": dict(status, provider="agent")},
        {"reader": dict(status, capabilities=["navigate"])},
        {"version": True},
    ):
        with pytest.raises(ValueError):
            parse_grant({**request, **override})
