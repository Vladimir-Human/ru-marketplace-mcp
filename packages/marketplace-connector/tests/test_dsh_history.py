"""Wire the real native launch environment into an empty, offline watch scan."""

# START_MODULE_CONTRACT
# PURPOSE: Prove the approved native row reaches both local watch tools with no path input.
# SCOPE: Run only the settings projection in Node and read a missing database under a temporary root.
# DEPENDS: M-DSH-SETTINGS; M-WATCH-SCAN; M-PRICE-HISTORY; pytest; Node; stdlib json,os,pathlib,shutil,subprocess.
# LINKS: R-DSH-SETTINGS.mount; R-GROCERY-WATCH.storage; R-PRICE-WATCHLIST.opt-in; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_native_history_enables_an_empty_scan: Cross-runtime contract without profile or marketplace I/O.
# END_MODULE_MAP

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from compare_connector.intel_hooks import run_watchlist_action
from compare_connector.watch_scan import run_watchlist_scan
from mcp_core.errors import BadRequestError
from mcp_core.price_history import resolve_history_db_path
from mcp_core.watchlist import resolve_watchlist_db_path

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.req("R-DSH-SETTINGS.mount", "R-GROCERY-WATCH.storage", "R-PRICE-WATCHLIST.opt-in", "R-OFFLINE")
async def test_native_history_enables_an_empty_scan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def never(*args, **kwargs):
        pytest.fail("an empty scan must not contact a store")

    node = shutil.which("node")
    assert node, "Node is required to exercise the native server launch plan"
    projection = (
        "import {resolveSettings, serverEntry} from './dsh-native/setup/settings.js';"
        "const approved = {enabled:true, runner:'checkout', checkout:process.cwd(), groceryTools:true, priceHistory:true};"
        "process.stdout.write(JSON.stringify(serverEntry(resolveSettings(approved, {})).env));"
    )
    launch = subprocess.run(
        [node, "--input-type=module", "-e", projection],
        cwd=ROOT,
        env={key: os.environ[key] for key in ("PATH", "SystemRoot") if key in os.environ},
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    child = json.loads(launch.stdout)
    assert child["MCP_PRICE_HISTORY"] == child["MARKETPLACE_GROCERY_TOOLS"] == "1"
    assert not any(key.endswith("_DB") for key in child)
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB", "MARKETPLACE_DSH_WATCHLIST_HISTORY"):
        monkeypatch.delenv(key, raising=False)
    for key, value in child.items():
        monkeypatch.setenv(key, value)
    expected = resolve_history_db_path()
    assert expected is not None and expected.is_relative_to(tmp_path)
    result = await run_watchlist_scan(search=never)
    assert result.enabled and result.complete and not result.checks and not result.events
    assert resolve_watchlist_db_path() == expected
    assert run_watchlist_action("list").enabled
    with pytest.raises(BadRequestError):
        await run_watchlist_scan(search=never, options={"db_path": str(tmp_path / "model.sqlite")})
    assert not list(tmp_path.iterdir())
