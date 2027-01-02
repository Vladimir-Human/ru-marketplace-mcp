"""Keep process startup out of the per-fixture cost without reusing a document.

START_MODULE_CONTRACT
PURPOSE: Check Node reuse, fresh JavaScript state, and recovery after a hard timeout.
SCOPE: Trusted extractor expressions over the committed UTF-8 fixture; no live browser.
DEPENDS: mcp_core.domtest, pytest, os, pathlib, subprocess.
LINKS: M-DOMTEST; R-DOMTEST.session.
END_MODULE_CONTRACT
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from mcp_core.domtest import jsdom_available, run_extractor

_HTML = Path(__file__).parent / "fixtures" / "utf8_roundtrip.html"
_MUTATE = """() => {
    const title = document.querySelector(".title");
    const result = [title.textContent, location.href, window.seen ?? null, Array.prototype.seen ?? null];
    title.remove();
    window.seen = Array.prototype.seen = true;
    return {result};
}"""


@pytest.mark.req("R-DOMTEST.session")
def test_shared_runtime_still_reads_each_document_from_scratch(monkeypatch, tmp_path):
    """Count real launches, not elapsed seconds. A clock threshold would depend on the runner."""
    if not jsdom_available():
        pytest.skip("DOM test needs Node and jsdom")
    # Start a distinct resolution scope, even if the preceding test warmed the shared runner.
    monkeypatch.setenv("NODE_PATH", str(tmp_path), prepend=os.pathsep)
    popen = subprocess.Popen
    launches = []

    def launch(*args, **kwargs):
        proc = popen(*args, **kwargs)
        if args and isinstance(args[0], list) and Path(args[0][0]).stem.lower() == "node":
            launches.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", launch)
    for path in ("one", "two"):
        url = f"https://example.test/{path}"
        result = run_extractor(_MUTATE, _HTML, page_url=url)
        assert result["result"] == ["Ноутбук Леново", url, None, None]
        if path == "one":
            runner = launches[-1]
    assert launches[-1] is runner and runner.poll() is None

    # Mutation suites overwrite one path at the same URL, sometimes keeping its byte length.
    path = tmp_path / "same.html"
    text = _HTML.read_text(encoding="utf-8")
    for label in ("Ноутбук Леново", "Ноутбук Хуавей"):
        path.write_text(text.replace("Ноутбук Леново", label), encoding="utf-8")
        assert run_extractor(_MUTATE, path, page_url=url)["result"] == [label, url, None, None]

    # The deadline must kill the stalled worker, not just abandon its reply in the pipe.
    slow = "() => { const stop = Date.now() + 2000; while (Date.now() < stop) {} return {}; }"
    with pytest.raises(subprocess.TimeoutExpired):
        run_extractor(slow, _HTML, page_url=url, timeout_s=0.05)
    assert runner.poll() is not None
    assert run_extractor(_MUTATE, _HTML, page_url=url)["result"] == ["Ноутбук Леново", url, None, None]
    assert launches[-1] is not runner


@pytest.mark.req("R-DOMTEST.session")
def test_dom_probe_uses_a_limited_child_environment(monkeypatch, tmp_path):
    """Allow Node to find a user-specified module path without exporting unrelated settings."""
    sentinel = "MCP_DOMTEST_PARENT_ONLY"
    monkeypatch.setenv(sentinel, "synthetic")
    monkeypatch.setenv("NODE_PATH", str(tmp_path))
    seen = []

    def probe(*args, env, **kwargs):
        seen.append((env.get("NODE_PATH"), sentinel in env))
        return subprocess.CompletedProcess(args, 1, stdout=b"")

    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr("mcp_core.domtest.shutil.which", lambda _: "node")
    assert not jsdom_available()
    assert seen == [(str(tmp_path), False)]


@pytest.mark.req("R-DOMTEST.session")
def test_slow_module_probe_is_not_a_missing_dependency(monkeypatch):
    """A broken runner must fail the offline gate, not remove coverage."""

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("node", 30)

    monkeypatch.setattr("mcp_core.domtest.shutil.which", lambda _: "node")
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        jsdom_available()


@pytest.mark.req("R-DOMTEST.session")
def test_invalid_extractor_data_keeps_the_utf8_diagnostic():
    """Invalid data must not get replaced by an empty result or an unreadable byte string."""
    if not jsdom_available():
        pytest.skip("DOM test needs Node and jsdom")
    with pytest.raises(AssertionError, match="не JSON"):
        run_extractor("() => 'не JSON'", _HTML, page_url="https://example.test/")
