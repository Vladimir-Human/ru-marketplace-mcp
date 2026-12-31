"""Tests for ``mcp_core.process`` — worker isolation and process-tree teardown.

These live here rather than in a connector's suite because that is what they
test: the shared process primitives, not any marketplace. They arrived with the
Ozon connector (its tier-1 fetch runs in a subprocess) and moved here once the
same primitives became shared runtime.

Windows-specific branches are exercised on every platform through
``process.PLATFORM_OVERRIDE``, so Linux CI still covers the code paths only
Windows would take at runtime.
"""

from __future__ import annotations

import os

import pytest
from mcp_core import process


class _FakeProc:
    """Minimal Popen stand-in that records how it was torn down."""

    def __init__(self, captured: dict, pid: int = 12345) -> None:
        self.pid = pid
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._captured = captured

    def poll(self):
        return None

    def kill(self):
        self._captured["killed"] = True

    def wait(self, timeout=None):
        self._captured["wait_timeout"] = timeout


def test_safe_child_env_does_not_case_fold_on_posix(monkeypatch):
    """A lowercase 'path' must not slip through the POSIX allowlist.

    Case-folding is correct on Windows (env keys are case-insensitive there) and
    wrong on POSIX, where 'path' and 'PATH' are different variables.
    """
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    monkeypatch.setitem(os.environ, "path", "lowercase-secret")

    assert process.safe_child_env().get("path") is None


def test_safe_child_env_case_folds_on_windows(monkeypatch):
    """Under the Windows rule, a differently-cased allowlist key still passes.

    Windows environment keys are case-insensitive, so 'LocalAppData' and
    'LOCALAPPDATA' are the same variable and both belong in a child environment.
    POSIX keys are matched verbatim (covered by the test above).

    The environment is injected as a plain mixed-case dict rather than through
    monkeypatch.setitem(os.environ, ...): real os.environ on Windows upper-cases
    keys on write, so a mixed-case probe set that way would be silently folded
    to LOCALAPPDATA before safe_child_env ever sees it, making the case-fold
    rule unobservable. The dict keeps the mixed case the function must handle.
    """
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    monkeypatch.setattr(
        process.os,
        "environ",
        {
            "LocalAppData": r"C:\Users\op\AppData\Local",
            "SystemRoot": r"C:\Windows",
        },
    )

    env = process.safe_child_env()

    assert env.get("LocalAppData") == r"C:\Users\op\AppData\Local"
    assert env.get("SystemRoot") == r"C:\Windows"


def test_safe_child_env_excludes_secrets_on_every_platform(monkeypatch):
    monkeypatch.setitem(os.environ, "OZON_SENTINEL_SECRET", "leak")
    monkeypatch.setitem(os.environ, "AWS_SECRET_ACCESS_KEY", "leak")

    env = process.safe_child_env()

    assert "OZON_SENTINEL_SECRET" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_safe_child_env_preserves_utf8_encoding_variables(monkeypatch):
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    monkeypatch.setattr(
        process.os,
        "environ",
        {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "SECRET_KEY": "nope"},
    )
    assert process.safe_child_env() == {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    monkeypatch.setattr(
        process.os,
        "environ",
        {"PythonUtf8": "1", "PythonIoEncoding": "utf-8", "SECRET_KEY": "nope"},
    )
    assert process.safe_child_env() == {"PythonUtf8": "1", "PythonIoEncoding": "utf-8"}


def test_worker_process_kwargs_per_platform(monkeypatch):
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    assert process.worker_process_kwargs() == {"start_new_session": True}

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    kwargs = process.worker_process_kwargs()
    assert "creationflags" in kwargs
    assert kwargs["creationflags"] == 0x00000200 | 0x08000000


def test_terminate_worker_tree_uses_absolute_taskkill_and_sanitized_env(monkeypatch):
    """On Windows: kill the whole tree via an absolute, un-hijackable taskkill.

    Runs on every platform via PLATFORM_OVERRIDE, so the Windows contract is
    covered by CI on Linux and macOS too.
    """
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    monkeypatch.setenv("OZON_SENTINEL_SECRET", "leak")
    # A hijacked environment must not be able to redirect taskkill.
    monkeypatch.setenv("SystemRoot", r"C:\attacker")
    monkeypatch.setenv("WINDIR", r"C:\attacker")
    monkeypatch.setattr(process.subprocess, "run", fake_run)

    process.terminate_process_tree(_FakeProc(captured))

    assert captured["argv"][0].lower().endswith(r"\system32\taskkill.exe")
    assert not captured["argv"][0].lower().startswith(r"c:\attacker")
    assert captured["argv"][1:] == ["/PID", "12345", "/T", "/F"]
    assert "OZON_SENTINEL_SECRET" not in captured["kwargs"]["env"]
    assert captured["kwargs"]["env"]["SystemRoot"].lower() != r"c:\attacker"
    assert captured["wait_timeout"] == 0.5


def test_terminate_worker_tree_kills_process_group_on_posix(monkeypatch):
    """On POSIX: SIGKILL the child's process group, never a bare kill()."""
    captured: dict = {}
    killed: dict = {}

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    # Patch the connector's own seam rather than os.getpgid/os.killpg: those do
    # not exist on Windows, so patching them made this test unrunnable there.
    monkeypatch.setattr(process, "kill_process_group", lambda pid: killed.update(pid=pid))

    process.terminate_process_tree(_FakeProc(captured))

    assert killed["pid"] == 12345
    assert "killed" not in captured  # the group kill succeeded, so no fallback
    assert captured["wait_timeout"] == 0.5


def test_terminate_worker_tree_falls_back_to_kill_when_killpg_fails(monkeypatch):
    """A failed killpg must degrade to proc.kill(), never propagate."""
    captured: dict = {}

    def boom(_pid):
        raise ProcessLookupError("gone")

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    monkeypatch.setattr(process, "kill_process_group", boom)

    process.terminate_process_tree(_FakeProc(captured))

    assert captured.get("killed") is True


def test_kill_process_group_uses_posix_signalling(monkeypatch):
    """The POSIX path signals the whole group, not just the child pid."""
    calls: dict = {}

    # The target group below is synthetic. Do not mix it with an actual runner group of the same id.
    monkeypatch.setattr(process.os, "getpgrp", lambda: 7777, raising=False)
    monkeypatch.setattr(process.os, "getpgid", lambda pid: pid + 1000, raising=False)
    monkeypatch.setattr(process.os, "killpg", lambda pgid, sig: calls.update(pgid=pgid, sig=sig), raising=False)
    monkeypatch.setattr(process.signal, "SIGKILL", 9, raising=False)

    process.kill_process_group(42)

    assert calls == {"pgid": 1042, "sig": 9}


def test_kill_process_group_refuses_where_process_groups_do_not_exist(monkeypatch):
    """On Windows os.killpg simply does not exist, so this must raise cleanly.

    terminate_process_tree turns that into a proc.kill() fallback; what matters
    here is that it raises AttributeError rather than crashing on a missing name.
    """
    monkeypatch.delattr(process.os, "killpg", raising=False)

    with pytest.raises(AttributeError):
        process.kill_process_group(42)


def test_proxy_env_vars_are_excluded_from_the_worker_environment(monkeypatch):
    """The child env allowlist must not leak proxy configuration."""
    monkeypatch.setenv("HTTPS_PROXY", "http://leaky:8080")
    monkeypatch.setenv("ALL_PROXY", "http://leaky:8080")
    child_env = process.safe_child_env()
    assert "HTTPS_PROXY" not in child_env
    assert "ALL_PROXY" not in child_env


@pytest.mark.req("R-CROSS-PLATFORM")
def test_taskkill_env_supplies_trusted_system_drive_and_path_without_hijack(monkeypatch):
    """Trusted SystemDrive and PATH avoid multi-second Windows taskkill stalls without trusting os.environ."""
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    monkeypatch.setenv("PATH", r"C:\attacker\bin")
    monkeypatch.setenv("SystemDrive", "Z:")
    monkeypatch.setenv("SystemRoot", r"C:\attacker")

    env = process.taskkill_env()
    sysdir = process.windows_system_dir()
    root = str(sysdir.parent)

    assert env["SystemRoot"] == root
    assert env["WINDIR"] == root
    assert env["SystemDrive"] == sysdir.drive
    assert env["PATH"] == f"{sysdir};{root};{sysdir / 'Wbem'}"
    assert r"C:\attacker" not in env["PATH"]


@pytest.mark.req("R-CROSS-PLATFORM")
def test_terminate_process_tree_falls_back_to_kill_when_taskkill_returns_nonzero(monkeypatch):
    """Chrome 158 on Windows can cause taskkill /T /F to exit 255 without killing the parent; proc.kill must run."""
    import subprocess

    captured: dict = {}

    def failing_taskkill(argv, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(argv, 255)

    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "nt")
    monkeypatch.setattr(process.subprocess, "run", failing_taskkill)

    process.terminate_process_tree(_FakeProc(captured))

    assert captured["timeout"] is not None and captured["timeout"] >= 5
    assert captured.get("killed") is True


@pytest.mark.req("R-CROSS-PLATFORM")
def test_windows_system_dir_ignores_truncated_buffer_size_and_falls_back(monkeypatch):
    """GetSystemDirectoryW returns required size >= len(buf) without writing buf; must not return empty relative path."""
    import ctypes
    from types import SimpleNamespace

    monkeypatch.setattr(process.os, "name", "nt")

    def fake_get_system_directory(_buf, _size):
        # Always report a required size larger than the buffer without populating buf.
        return 512

    fake_windll = SimpleNamespace(kernel32=SimpleNamespace(GetSystemDirectoryW=fake_get_system_directory))
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    resolved = process.windows_system_dir()
    assert str(resolved) == r"C:\Windows\System32"
    assert process.taskkill_cmd() == r"C:\Windows\System32\taskkill.exe"


@pytest.mark.req("R-CROSS-PLATFORM")
def test_kill_process_group_refuses_to_signal_the_callers_own_group(monkeypatch):
    """A child spawned without start_new_session shares our PGID; never SIGKILL ourselves."""
    signalled: list[tuple[int, int]] = []

    monkeypatch.setattr(process.os, "getpgrp", lambda: 7777, raising=False)
    monkeypatch.setattr(process.os, "getpgid", lambda _pid: 7777, raising=False)
    monkeypatch.setattr(process.os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)), raising=False)
    monkeypatch.setattr(process.signal, "SIGKILL", 9, raising=False)

    with pytest.raises(ProcessLookupError):
        process.kill_process_group(42)
    assert signalled == []

    # Through terminate_process_tree this degrades cleanly to proc.kill().
    captured: dict = {}
    monkeypatch.setattr(process, "PLATFORM_OVERRIDE", "posix")
    process.terminate_process_tree(_FakeProc(captured, pid=42))
    assert captured.get("killed") is True
    assert signalled == []


@pytest.mark.req("R-CROSS-PLATFORM")
def test_terminate_process_tree_reaps_a_real_child_and_grandchild_and_closes_pipes(tmp_path):
    """Real OS process-tree proof (no mocked taskkill/killpg): both child and grandchild die and pipes close."""
    import ctypes
    import os
    import subprocess
    import sys
    import time

    def wait_pid_exit(pid: int, timeout_s: float) -> bool:
        if sys.platform == "win32":
            synchronize = 0x00100000
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(synchronize, False, pid)
            if not handle:
                return True
            try:
                return kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) == 0
            finally:
                kernel32.CloseHandle(handle)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            time.sleep(0.01)
        return False

    grandchild_code = "import os, time; print(f'ready {os.getpid()}', flush=True); time.sleep(30)"
    parent_code = (
        f"import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-u', '-c', {grandchild_code!r}]); "
        "time.sleep(30)"
    )

    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", parent_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=process.safe_child_env(),
        **process.worker_process_kwargs(),
    )
    grandchild_pid: int | None = None
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
        assert ready_line.startswith("ready "), f"grandchild never signalled readiness: {ready_line!r}"
        grandchild_pid = int(ready_line.split()[1])
        assert not wait_pid_exit(grandchild_pid, 0.0), "grandchild exited before terminate_process_tree"

        process.terminate_process_tree(proc)

        assert proc.poll() is not None, "parent worker must be reaped"
        assert proc.stdin is not None and proc.stdin.closed
        assert proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
        assert wait_pid_exit(grandchild_pid, 5.0), "grandchild process survived terminate_process_tree"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        if grandchild_pid is not None and not wait_pid_exit(grandchild_pid, 0.0):
            try:
                os.kill(grandchild_pid, 9)
            except OSError:
                pass
