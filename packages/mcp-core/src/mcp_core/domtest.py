"""Run a connector's real DOM extractor against captured markup.

Four connectors read prices out of a rendered page, and the extractor JS is the
one layer their unit tests never touched: every DNS/Citilink/Lamoda test
monkeypatches the CDP render call and feeds an already-parsed dict. That is
exactly where the July 2026 bugs lived — a page full of products came back with
`title: null` and `price: null`, and 707 tests stayed green.

Closing that hole needs a real DOM. This module executes the connector's actual
extractor source against captured markup in jsdom, so a test can assert on what
the parser produces from bytes the site really served.

Why it lives in mcp-core rather than in one connector's tests: the harness was
written twice before this — once for DNS, once for Citilink, fifty near-identical
lines each. A third source would have made three. Tile resolution and price
selection are already shared through :mod:`mcp_core.dom`; the thing that proves
them belongs in the same place.

**jsdom is an optional developer tool, never a runtime dependency.** Install it
wherever Node resolves from (`npm install jsdom`, or point `NODE_PATH` at an
existing copy) and the DOM assertions run; without it :func:`run_extractor`
raises :class:`JsdomUnavailable` and the calling test is expected to skip. The
pure-Python half of every suite runs either way, so a machine without Node still
gets the price-selection coverage.

Usage::

    from mcp_core.domtest import JsdomUnavailable, run_extractor

    def test_the_grid_parses():
        try:
            payload = run_extractor(server._SEARCH_EXTRACT_JS, FIXTURE, page_url=...)
        except JsdomUnavailable as exc:
            pytest.skip(str(exc))
        assert payload["items"]

One caveat worth knowing before writing assertions: **jsdom does not implement
``innerText``**. That is not a limitation to work around — it is the reason the
shared extractors read ``textContent``. ``innerText`` depends on layout and CSS
visibility, so it differs between a warm tab and a freshly navigated one and
cannot be asserted on reproducibly. An extractor that needs ``innerText`` to work
is an extractor this harness cannot vouch for, by design.
"""
# START_MODULE_CONTRACT
# PURPOSE: Amortize Node and jsdom startup without sharing page or extractor state.
# SCOPE: Developer-only harness for committed markup and trusted connector code. Never a browser transport.
# DEPENDS: mcp_core.process; Node and optional jsdom; stdlib atexit,concurrent.futures,contextlib,functools,json,os,pathlib,shutil,subprocess,threading.
# LINKS: M-DOMTEST; M-DOM; M-PROCESS; R-DOMTEST.session; R-OFFLINE; R-CROSS-PLATFORM.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# JsdomUnavailable: Signal missing Node/jsdom so callers can skip optional DOM checks.
# _node / _environment / _resolve_jsdom: Resolve Node and probe jsdom in the same limited environment.
# jsdom_available: Report whether the optional DOM harness can execute.
# _start_exchange / _exchange: Frame one bounded exchange, preserving Unicode and embedded newlines.
# _Runner / _runner: Serialize requests, bound worker lifetime and reclaim pipes on failure or exit.
# run_extractor: Reread the fixture and evaluate the actual extractor in a fresh window.
# END_MODULE_MAP

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
from concurrent.futures import Future
from contextlib import suppress
from functools import cache
from pathlib import Path
from typing import Any

from mcp_core.process import safe_child_env, worker_process_kwargs

__all__ = ["JsdomUnavailable", "jsdom_available", "run_extractor"]

# START_BLOCK_DOM_ENGINE
_PROBE_JS = """
try {
    process.stdout.write(require.resolve('jsdom'));
} catch (err) {
    if (err.code !== 'MODULE_NOT_FOUND') throw err;
}
"""

# Only the library is shared. Mutation tests rewrite a single path between reads.
# outside-only gives each trusted extractor fresh JS globals; markup scripts stay inert.
_RUNNER_JS = r"""
const fs = require('node:fs');
const lines = require('node:readline').createInterface({input: process.stdin, crlfDelay: Infinity});
const { JSDOM, VirtualConsole } = require('jsdom');

function extract([path, url, source]) {
    const dom = new JSDOM(fs.readFileSync(path, 'utf8'), {
        url, runScripts: 'outside-only', virtualConsole: new VirtualConsole(),
    });
    try {
        const fn = dom.window.eval('(' + source + ')');
        const out = fn();
        return typeof out === 'string' ? out : JSON.stringify(out);
    } finally {
        dom.window.close();
    }
}
lines.on('line', line => {
    let reply;
    try {
        reply = {value: extract(JSON.parse(line))};
    } catch (err) {
        reply = {error: String(err?.stack || err).slice(0, 1500)};
    }
    process.stdout.write(JSON.stringify(reply) + '\n');
});
"""


class JsdomUnavailable(RuntimeError):
    """Node or jsdom is not installed, so the DOM-level check cannot run."""


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        raise JsdomUnavailable("node not available — DOM-level extractor check skipped")
    return node


def _environment() -> dict[str, str]:
    env = safe_child_env()
    if "NODE_PATH" in os.environ:
        env["NODE_PATH"] = os.environ["NODE_PATH"]
    return env


def _resolve_jsdom() -> str | None:
    """The separate raw-Node type checks need the actual module directory, not just a flag."""
    try:
        node = _node()
    except JsdomUnavailable:
        return None
    # Only absence is optional. In particular, a dead or slow executable must not turn tests into skips.
    probe = subprocess.run(
        [node, "-e", _PROBE_JS],
        capture_output=True,
        env=_environment(),
        check=True,
        timeout=30,
    )
    if not probe.stdout.strip():
        return None
    entry = Path(probe.stdout.decode("utf-8").strip())
    for parent in entry.parents:
        if parent.name == "node_modules":
            return str(parent)
        if parent.name == "jsdom":
            return str(parent.parent)  # Explicit NODE_PATH can also point outside a node_modules folder.
    raise AssertionError("jsdom resolved without an identifiable module directory")


def jsdom_available() -> bool:
    """Report missing optional tooling without caching a transient failure."""
    return _resolve_jsdom() is not None


def _exchange(child: subprocess.Popen[bytes], request: bytes) -> dict[str, Any]:
    assert child.stdin is not None and child.stdout is not None
    child.stdin.write(request)
    child.stdin.flush()
    raw = child.stdout.readline()
    if not raw:
        raise AssertionError(f"jsdom worker exited without a reply (status={child.poll()})")
    try:
        reply = json.loads(raw)
        if not isinstance(reply, dict):
            raise AssertionError("invalid jsdom worker reply")
        if "error" in reply:
            raise AssertionError(f"extractor JS failed under jsdom:\n{reply['error']}")
        if not isinstance(reply.get("value"), str):
            raise AssertionError("extractor returned non-JSON output")
        return json.loads(reply["value"])
    except ValueError as exc:
        message = raw.decode("utf-8", errors="replace")
        raise AssertionError(f"extractor returned non-JSON output: {message[:400]!r}") from exc


def _start_exchange(child: subprocess.Popen[bytes], request: bytes) -> Future[dict[str, Any]]:
    """Bound the entire exchange, including pipe writes. Never wait for blocked I/O from cleanup."""
    response: Future[dict[str, Any]] = Future()

    def transfer() -> None:
        try:
            response.set_result(_exchange(child, request))
        except BaseException as exc:
            response.set_exception(exc)

    threading.Thread(target=transfer, daemon=True).start()
    return response


class _Runner:
    """One framed exchange at a time. Never reuse a failed pipe or replay an extractor."""

    def __init__(self, pid: int) -> None:
        self._pid = pid
        self._lock = threading.Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._scope: tuple[str, Path, dict[str, str]] | None = None
        self._remaining = 0

    def close(self) -> None:
        self._remaining = 0
        if self._child is not None and self._pid == os.getpid():
            child = self._child
            # This worker runs the JS in-process, without a shell or grandchildren. Confirm exit before
            # closing pipes a blocked I/O thread may own. If reaping fails, retain the handle for cleanup.
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
            for pipe in (child.stdin, child.stdout):
                if pipe is not None:
                    with suppress(BrokenPipeError):
                        pipe.close()
        self._child = None
        self._scope = None

    def execute(self, request: bytes, timeout: float) -> dict[str, Any]:
        with self._lock:
            node, env = _node(), _environment()
            scope = (node, Path.cwd(), env)
            if self._scope != scope or not self._remaining:
                self.close()
            if self._child is None:
                if _resolve_jsdom() is None:
                    raise JsdomUnavailable(
                        "jsdom not installed (npm install jsdom, or set NODE_PATH) — DOM check skipped"
                    )
                self._child = subprocess.Popen(
                    [node, "-e", _RUNNER_JS],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    env=env,
                    **worker_process_kwargs(),
                )
                self._scope = scope
                self._remaining = 64  # Bound retained JS heap even for many large mutation cases.
            self._remaining -= 1
            try:
                return _start_exchange(self._child, request).result(timeout=timeout)
            except TimeoutError as exc:
                self.close()
                raise subprocess.TimeoutExpired(node, timeout) from exc
            except BaseException:
                self.close()
                raise


@cache
def _runner(pid: int) -> _Runner:
    # After a fork the parent still owns its pipes and lock. Never signal it from the child.
    runner = _Runner(pid)
    atexit.register(runner.close)
    return runner


# END_BLOCK_DOM_ENGINE


def run_extractor(
    js_source: str,
    html_path: str | Path,
    *,
    page_url: str,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Execute ``js_source`` against ``html_path`` in jsdom and return its output.

    Args:
        js_source: the connector's extractor, verbatim. Pass the module constant
            (``server._SEARCH_EXTRACT_JS``) rather than a copy — a test that
            asserts on a re-typed extractor proves nothing about the shipped one.
        html_path: captured markup to parse.
        page_url: the document URL jsdom should report. Relative ``href``
            attributes resolve against it, so a wrong value silently changes
            every extracted product URL — pass the real search page.
        timeout_s: hard ceiling for each exchange, including a blocked write.

    Raises:
        JsdomUnavailable: node or jsdom missing; the caller should skip.
        AssertionError: the extractor threw or returned invalid JSON.
    """
    request = json.dumps([str(Path(html_path).absolute()), page_url, js_source]).encode("utf-8") + b"\n"
    return _runner(os.getpid()).execute(request, timeout_s)
