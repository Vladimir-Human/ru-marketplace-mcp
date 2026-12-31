"""Exercise the public-reader example, including the real connector, without any host profile."""
# START_MODULE_CONTRACT
# PURPOSE: Verify that the optional DSH example passes one public projection into the actual Python MCP tool.
# SCOPE: Offline portable CI path. The separate Node tests exercise installed Cordis, not an imitation here.
# DEPENDS: M-DSH-READER-EXAMPLE; M-DSH-BROWSER; M-DSH-PROVIDER; Node, jsdom, pytest, stdlib.
# LINKS: R-DSH-BROWSER; R-BROWSER-BRIDGE; R-LIVE-BUDGET; R-PYATEROCHKA-CONNECTOR.prices.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_piped_card_matches_capture: Cross-process success including the actual reader and parser.
# test_no_implicit_host: No consent and no installed host are independent fail-closed cases.
# END_MODULE_MAP

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/dsh-public-reader/run.mjs"
CHECK = ROOT / "scripts/test_dsh_public_reader.mjs"
GROUND_TRUTH = ROOT / "packages/pyaterochka-connector/tests/fixtures/card_promo_multibuy.provenance.json"


def _run(script: Path, *flags: str) -> dict:
    node = shutil.which("node")
    assert node, "Node is required for the offline DOM proof"
    # An intentionally invalid browser selector and a canary demonstrate that
    # the worker does not inherit a browser route or other ambient configuration.
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "TEMP", "TMP") if key in os.environ}
    env.update(MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA="not-a-provider", READER_TEST_CANARY="private-marker")
    result = subprocess.run(
        [node, str(script), *flags],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=50,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-1200:]
    assert "private-marker" not in result.stdout + result.stderr
    assert len(result.stdout.encode()) < 512 and len(result.stdout.splitlines()) == 1
    return json.loads(result.stdout)


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-BRIDGE", "R-LIVE-BUDGET", "R-PYATEROCHKA-CONNECTOR.prices")
def test_piped_card_matches_capture() -> None:
    truth = json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))["ground_truth"]
    expected = {name: truth[name] for name in ("product_id", "price_rub", "old_price_rub", "card_price_rub")}
    assert _run(CHECK, "--portable-dom") == {
        "host": "direct-dom",
        "result": {"status": "ok", "tool": "pyaterochka_card", **expected, "reads": 1, "bookings": 1},
    }


@pytest.mark.req("R-DSH-BROWSER", "R-CREDENTIALS")
@pytest.mark.parametrize(("args", "status"), [((), "permission_denied"), (("--allow-public-fixture",), "unavailable")])
def test_no_implicit_host(args, status) -> None:
    assert _run(EXAMPLE, *args) == {"status": status}


@pytest.mark.req("R-BROWSER-BRIDGE", "R-CREDENTIALS")
async def test_worker_rejects_an_extra_request_field_before_writing(monkeypatch) -> None:
    worker = runpy.run_path(str(EXAMPLE.with_name("connector.py")))
    port = worker["FixturePort"]({})
    frames = []
    monkeypatch.setitem(port.read.__globals__, "_send", frames.append)
    monkeypatch.setitem(port.read.__globals__, "_receive", lambda: {})
    request = {
        "source": "pyaterochka",
        "operation": "card",
        "value": "3485660",
        "version": 1,
        "wait_ms": 8000,
        "timeout_ms": 20000,
        "max_body_bytes": 2097152,
        "script": "blocked",
    }
    with pytest.raises(PermissionError):
        await port.read(request)
    assert not frames and port.reads == 0
