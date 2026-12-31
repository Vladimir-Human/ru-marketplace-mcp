"""Recovery of interrupted stop gates on a real temporary filesystem, without a browser or process access."""
# START_MODULE_CONTRACT
# PURPOSE: Verify exclusive stop-lock acquisition rollback and conservative legacy partial-lock recovery.
# SCOPE: Injected writer/OS boundaries; real service metadata, lease gates, previews and cleanup.
# DEPENDS: pytest; mcp_core.lifecycle,transport.lifecycle,transport.cleanup,transport.chrome_cdp.
# LINKS: M-BROWSER-LIFECYCLE; M-SAFE-CLEANUP; R-MANAGED-LIFECYCLE.shutdown; R-MANAGED-LIFECYCLE.cleanup.
# END_MODULE_CONTRACT

from __future__ import annotations

import errno
import json
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from mcp_core import lifecycle as native
from mcp_core.errors import TransportDownError
from mcp_core.transport import cdp_port, chrome_cdp, cleanup, lifecycle


def _age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


@pytest.fixture
def owned(tmp_path, monkeypatch):
    profile = tmp_path / "Chrome-Scraping"
    profile.mkdir()
    root = profile / lifecycle.STATE_DIR
    exe = tmp_path / ("chrome.exe" if os.name == "nt" else "chrome")
    exe.touch()
    state = SimpleNamespace(
        root=root,
        gate=root / lifecycle.GATE,
        launch=root / lifecycle.LAUNCH,
        born=time.time_ns() // 1000 - 7200_000_000,
        gone=False,
        events=[],
    )
    args = (
        str(exe),
        "--remote-debugging-port=9222",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        lifecycle.launch_marker(),
        "about:blank",
    )
    child = native.Process(72651, state.born, str(exe), args, os.getpid())

    def birth(pid):
        if pid == child.pid:
            if state.gone:
                raise ProcessLookupError
            return state.born
        if pid == os.getpid():
            return child.created_us - 1
        raise PermissionError

    async def close(launch):
        state.events.append("close")
        state.gone = True

    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(profile))
    monkeypatch.setenv("CHROME_CDP_HOST", "127.0.0.1")
    monkeypatch.setenv("CHROME_CDP_PORT", "9222")
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: profile)
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: str(exe))
    monkeypatch.setattr(cleanup, "_checkout", lambda: None)
    monkeypatch.setattr(cleanup, "_temp_root", lambda: None)
    monkeypatch.setattr(native, "birth_us", birth)
    monkeypatch.setattr(native, "browser_processes", lambda pid: (child,))
    monkeypatch.setattr(native, "windows_tree_owned", lambda tree: True)
    monkeypatch.setattr(native, "owns_endpoint", lambda *args: True)
    monkeypatch.setattr(native, "signal_tree", lambda *a, **kw: pytest.fail("unexpected signal"))
    monkeypatch.setattr(lifecycle, "_request_close", close)
    process = SimpleNamespace(pid=child.pid, args=args, poll=lambda: None)
    assert lifecycle.record_launch(process, profile, "127.0.0.1", 9222, new_profile=True)
    _age(state.launch, 3600)
    assert lifecycle.inspect_browser().owned
    return state


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
@pytest.mark.parametrize("failure", ["open", "write", "short", "flush", "fsync", "close"])
async def test_stop_disk_failure_rolls_back_only_own_gate_and_allows_retry(owned, monkeypatch, failure):
    original = os.fdopen

    def disk_full(*args):
        raise OSError(errno.ENOSPC, "private failure detail")

    @contextmanager
    def writer(fd, kwargs):
        with original(fd, "wb", **kwargs) as stream:

            def write(data):
                if failure == "write":
                    disk_full()
                return stream.write(data[:1] if failure == "short" else data)

            yield SimpleNamespace(
                write=write, flush=disk_full if failure == "flush" else stream.flush, fileno=stream.fileno
            )
        if failure == "close":
            disk_full()

    def fault(fd, mode, **kwargs):
        if mode != "wb":
            return original(fd, mode, **kwargs)
        assert owned.gate.exists()  # exclusive gate was acquired, not a failure before creation
        if failure == "open":
            disk_full()
        return writer(fd, kwargs)

    with monkeypatch.context() as faults:
        faults.setattr(os, "fdopen", fault)
        if failure == "fsync":
            faults.setattr(os, "fsync", disk_full)
        result = await lifecycle.stop_browser()
    assert not owned.gate.exists() and owned.launch.exists() and not owned.events
    assert not result["ok"] and result["state"] == "stop-lock-write-failed"
    assert "private" not in str(result) and "space" in result["advice"]
    with lifecycle.browser_operation():
        assert lifecycle._leases(owned.root).active == 1
    assert (await lifecycle.stop_browser())["ok"] and owned.events == ["close"]


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup", "R-MANAGED-LIFECYCLE.shutdown")
@pytest.mark.parametrize("gone", [False, True])
async def test_only_apply_recovers_old_empty_gate_of_proven_launch(owned, gone):
    owned.gone = gone
    owned.gate.touch()
    _age(owned.gate, 900)
    plan = cleanup.plan_cleanup(processes=False)
    gate = next(a for a in plan.public()["artifacts"] if a["kind"] == "stop-lock")
    assert gate["action"] == "remove" and owned.gate.exists()
    with pytest.raises(TransportDownError):
        with lifecycle.browser_operation():
            pytest.fail("preview unlocked the browser")
    result = await cleanup.apply_cleanup(plan)
    assert result["ok"] and not owned.gate.exists() and not owned.events
    with lifecycle.browser_operation():
        assert not owned.events
    assert not cleanup.plan_cleanup(processes=False).public()["candidates"]


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup", "R-MANAGED-LIFECYCLE.diagnostics")
@pytest.mark.parametrize(
    "case", ["recent", "foreign", "reused", "unknown", "lease", "linked", "missing", "malformed", "older-than-launch"]
)
async def test_unproven_gate_is_preserved_blocks_operations_and_reports_failure(owned, case, monkeypatch):
    owned.gate.write_bytes(b"foreign" if case == "foreign" else b"")
    if case != "recent":
        _age(owned.gate, 5400 if case == "older-than-launch" else 900)
    if case == "reused":
        owned.born += 1
    elif case == "unknown":
        monkeypatch.setattr(native, "owns_endpoint", lambda *args: False)
    elif case == "lease":
        path = owned.root / ("lease-" + "a" * 32 + ".json")
        path.write_text(json.dumps({"pid": os.getpid(), "handoff_until": None}), encoding="utf-8")
    elif case == "linked":
        (owned.root / "foreign").hardlink_to(owned.gate)
    elif case == "missing":
        owned.launch.unlink()
    elif case == "malformed":
        owned.launch.write_bytes(b"{}")
    plan = cleanup.plan_cleanup(processes=False)
    result = await cleanup.apply_cleanup(plan)
    assert not result["ok"] and result["skipped"] >= 1
    assert "stop-lock" in cleanup.format_plan(plan.public()) and "retry" in cleanup.format_plan(plan.public()).lower()
    assert str(owned.root) not in str(result) and owned.gate.exists() and not owned.events
    with pytest.raises(TransportDownError, match="cleanup --artifacts"):
        lifecycle._check_gate(owned.root)


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
@pytest.mark.parametrize("change", ["gate", "launch", "process"])
async def test_cleanup_rechecks_the_exact_gate_and_authorizing_generation(owned, change):
    owned.gate.touch()
    _age(owned.gate, 900)
    plan = cleanup.plan_cleanup(processes=False)
    assert plan.public()["candidates"] == 1
    if change == "process":
        owned.born += 1
    else:
        target = owned.gate if change == "gate" else owned.launch
        replacement = owned.root / "replacement"
        replacement.write_bytes(target.read_bytes())
        _age(replacement, 900 if change == "gate" else 3600)
        replacement.replace(target)
    result = await cleanup.apply_cleanup(plan)
    assert not result["ok"] and result["skipped"] == 1 and owned.gate.exists() and not owned.events


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown", "R-MANAGED-LIFECYCLE.ownership")
async def test_replacement_between_write_and_gate_handoff_never_authorizes_or_gets_unlinked(owned, monkeypatch):
    original = lifecycle.file_identity
    replacement = owned.root / "replacement"
    replacement.write_bytes(b"71888\n")

    def swap(path):
        if path == owned.gate and replacement.exists() and path.stat().st_size:
            replacement.replace(path)
        return original(path)

    monkeypatch.setattr(lifecycle, "file_identity", swap)
    result = await lifecycle.stop_browser()
    assert not result["ok"] and not owned.events and owned.gate.read_bytes() == b"71888\n"
    assert owned.launch.exists()
