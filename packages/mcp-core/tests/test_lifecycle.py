"""Managed browser: real launch/lease state, synthetic OS, CDP and signal boundaries."""
# START_MODULE_CONTRACT
# PURPOSE: Prove dedicated-process attribution and bounded cooperative shutdown offline.
# SCOPE: No system process enumeration, real browser, signal or user data.
# DEPENDS: pytest; mcp_core.lifecycle,transport.chrome_cdp,transport.lifecycle,transport.browser_handoff.
# LINKS: M-PROCESS-LIFECYCLE; M-BROWSER-LIFECYCLE; R-MANAGED-LIFECYCLE.
# END_MODULE_CONTRACT

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from mcp_core import __version__
from mcp_core.errors import TransportDownError
from mcp_core.transport import browser_handoff, cdp_port, chrome_cdp
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    profile = tmp_path / "Chrome-Scraping"
    profile.mkdir()
    exe = tmp_path / ("chrome.exe" if os.name == "nt" else "chrome")
    exe.touch()
    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(profile))
    monkeypatch.setenv("CHROME_CDP_HOST", "127.0.0.1")
    monkeypatch.delenv("CHROME_CDP_PORT", raising=False)
    monkeypatch.delenv("CHROME_CDP_PORT_FALLBACK", raising=False)
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: profile)
    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: str(exe))
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
    monkeypatch.setattr(chrome_cdp, "CDP_HOST", "127.0.0.1")
    monkeypatch.setattr(chrome_cdp, "CDP_PORT", 9222)
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)
    monkeypatch.setattr(chrome_cdp, "_last_spawn", None)
    monkeypatch.setattr(chrome_cdp, "STEALTH", False)
    monkeypatch.setattr(chrome_cdp, "HEADLESS", False)
    monkeypatch.setattr(chrome_cdp, "_AUTOSTART_LOCK", asyncio.Lock())
    monkeypatch.setattr(chrome_cdp, "_autostart_failure", None)
    monkeypatch.setattr(chrome_cdp, "_probe_active_cdp", lambda: CdpProbe(CdpPortState.UNREACHABLE))
    pid = 72001
    born = time.time_ns() // 1000 - 35_000_000
    child = SimpleNamespace(pid=pid, poll=lambda: None)

    def spawn(args, **kwargs):
        child.args = list(args)
        return child

    async def ready(timeout_s):
        return CdpPortState.READY

    monkeypatch.setattr(chrome_cdp, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=-3))
    monkeypatch.setattr(chrome_cdp, "_wait_for_cdp_port", ready)
    return SimpleNamespace(profile=profile, root=profile / ".cdp-lifecycle", child=child, exe=str(exe), born=born)


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
@pytest.mark.parametrize("auto", [True, False])
async def test_both_launchers_bind_private_state_to_the_actual_child(monkeypatch, isolated, auto):
    # No platform lookup on the old code either: a Popen double never starts a child.
    try:
        from mcp_core import lifecycle as native
    except ImportError:
        native = None
    if native is not None:
        monkeypatch.setattr(native, "birth_us", lambda pid: isolated.born)
    if auto:
        assert (await chrome_cdp._ensure_cdp_running())[0]
    else:
        assert (await chrome_cdp.start_browser())["started"]
    record = json.loads((isolated.root / "launch.json").read_text(encoding="utf-8"))
    assert record["pid"] == isolated.child.pid and record["created_us"] == isolated.born
    assert record["owner"] == "ru-marketplace-mcp" and record["version"] == __version__
    assert record["launcher_pid"] == os.getpid() and record["executable"] == isolated.exe
    assert record["host"] == "127.0.0.1" and record["port"] == 9222
    assert record["argv"] == isolated.child.args
    assert f"--user-data-dir={isolated.profile}" in record["argv"]
    assert any(a.startswith("--ru-marketplace-instance=") for a in isolated.child.args)
    assert not cdp_port.port_file_path(isolated.profile).exists()


@pytest.fixture
async def managed(isolated, monkeypatch):
    from mcp_core import lifecycle as native
    from mcp_core.transport import lifecycle as manager

    env = isolated
    env.events = []
    env.gone = False
    env.bound = True
    env.records = []
    env.manager = manager
    env.native = native
    env.record = env.root / "launch.json"

    def birth(pid):
        if pid == env.child.pid and not env.gone:
            return env.born
        if pid == os.getpid():
            return env.born - 1
        raise ProcessLookupError

    async def close(launch):
        env.events.append("close")
        env.gone = True

    def signal_tree(tree, *, force):
        env.events.append(("kill" if force else "terminate", {p.pid for p in tree}))
        env.gone = force

    monkeypatch.setattr(native, "birth_us", birth)
    monkeypatch.setattr(native, "browser_processes", lambda pid: tuple(env.records))
    monkeypatch.setattr(native, "windows_tree_owned", lambda tree: True)
    monkeypatch.setattr(native, "owns_endpoint", lambda *args, **kwargs: env.bound)
    monkeypatch.setattr(native, "signal_tree", signal_tree)
    monkeypatch.setattr(manager, "_request_close", close)
    assert (await chrome_cdp.start_browser())["ok"]
    env.main = native.Process(env.child.pid, env.born, env.exe, tuple(env.child.args), os.getpid())
    env.records.append(env.main)
    return env


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
@pytest.mark.parametrize(
    "reason",
    [
        "pid-reuse",
        "other-exe",
        "daily-profile",
        "extra-switch",
        "other-port",
        "missing-marker",
        "wrong-listener",
        "second-browser",
        "unknown",
        "remote",
        "invalid-host",
        "pinned-port",
        "inaccessible",
    ],
)
async def test_refuses_ambiguous_process_or_endpoint(monkeypatch, managed, reason):
    env = managed
    p = env.main
    args = list(p.argv)
    if reason == "pid-reuse":
        env.born += 1
        p = replace(p, created_us=env.born)
    elif reason == "other-exe":
        p = replace(p, executable=env.exe + ".foreign")
    elif reason == "daily-profile":
        args[3] = f"--user-data-dir={env.profile}-2"
    elif reason == "extra-switch":
        args.append("--user-data-dir=daily")
    elif reason == "other-port":
        args[1] = "--remote-debugging-port=9223"
    elif reason == "missing-marker":
        args = [arg for arg in args if not arg.startswith("--ru-marketplace-instance=")]
    elif reason == "wrong-listener":
        env.bound = False
    elif reason == "second-browser":
        env.records.append(replace(p, pid=72100, argv=(env.exe, f"--user-data-dir={env.profile}")))
    elif reason == "remote":
        monkeypatch.setenv("CHROME_CDP_HOST", "outside.invalid")
    elif reason == "invalid-host":
        monkeypatch.setenv("CHROME_CDP_HOST", "127.0.0.1/redirect")
    elif reason == "pinned-port":
        monkeypatch.setenv("CHROME_CDP_PORT", "9225")
    elif reason == "inaccessible":

        def denied(pid):
            raise PermissionError("sensitive path")

        monkeypatch.setattr(env.native, "browser_processes", denied)
    env.records[0] = replace(p, argv=tuple(args))
    if reason == "unknown":
        env.records.clear()
    result = await env.manager.stop_browser()
    assert not result["ok"] and not env.events and env.record.exists()
    assert "sensitive path" not in str(result) and str(env.profile) not in str(result)


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("owner", "other"),
        ("version", ""),
        ("pid", True),
        ("pid", -1),
        ("pid", 1),
        ("port", True),
        ("created_us", 1.5),
        ("host", "outside.invalid"),
        ("executable", "other"),
        ("argv", []),
    ],
)
async def test_corrupt_owner_record_cannot_authorize_a_stop(managed, field, value):
    data = json.loads(managed.record.read_bytes())
    data[field] = value
    managed.record.write_text(json.dumps(data), encoding="utf-8")
    assert not (await managed.manager.stop_browser())["ok"]
    assert not managed.events and managed.record.exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
async def test_normal_stop_removes_matching_service_state_and_allows_relaunch(managed, monkeypatch):
    env = managed
    cookie = env.profile / "never-touch-this-file"
    cookie.write_bytes(b"keep")
    assert cdp_port.write_persisted_port(env.profile, 9222, pid=env.main.pid)
    result = await env.manager.stop_browser()
    assert result["ok"] and env.events == ["close"]
    assert not env.record.exists() and not cdp_port.port_file_path(env.profile).exists()
    assert cookie.read_bytes() == b"keep"
    env.gone = False
    env.born += 1
    assert (await chrome_cdp.start_browser())["ok"]
    assert json.loads(env.record.read_bytes())["created_us"] == env.born


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
async def test_hung_close_escalates_only_the_verified_chrome_subtree(monkeypatch, managed):
    env = managed

    async def hangs(launch):
        env.events.append("close")
        await asyncio.Event().wait()

    child = replace(
        env.main, pid=72101, parent=env.main.pid, argv=(env.exe, "--type=renderer"), created_us=env.born + 1
    )
    env.records.extend(
        [child, replace(child, pid=72102, executable="unrelated"), replace(child, pid=72103, parent=1234)]
    )
    monkeypatch.setattr(env.manager, "_request_close", hangs)
    result = await asyncio.wait_for(env.manager.stop_browser(timeout_s=0.8), timeout=2)
    assert result["ok"]
    assert env.events == ["close", ("terminate", {env.main.pid, child.pid}), ("kill", {env.main.pid, child.pid})]


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
async def test_rechecks_ownership_before_escalation_and_preserves_replaced_state(monkeypatch, managed):
    env = managed

    async def replaced(launch):
        env.events.append("close")
        env.bound = False
        env.record.write_bytes(b"{}")

    monkeypatch.setattr(env.manager, "_request_close", replaced)
    result = await env.manager.stop_browser(timeout_s=0.4)
    assert not result["ok"] and env.events == ["close"] and env.record.read_bytes() == b"{}"


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
async def test_drain_blocks_new_operations_but_does_not_kill_an_active_one(managed, monkeypatch):
    env = managed
    entered, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def channel():
        entered.set()
        await release.wait()
        yield None

    monkeypatch.setattr(chrome_cdp, "_browser_cdp_channel", channel)
    active = asyncio.create_task(chrome_cdp.open_tabs([]))
    await asyncio.wait_for(entered.wait(), 1)
    pending = None
    try:
        assert env.manager.inspect_browser().public()["active_leases"] == 1
        # Observe the real, validated gate without competing with the inspection worker
        # for the entire stop deadline. An early return must wake the observer and fail.
        gate_or_done = asyncio.Event()
        real_gate = env.manager._stop_gate

        @contextmanager
        def observed_gate(root):
            with real_gate(root) as identity:
                gate_or_done.set()
                yield identity

        monkeypatch.setattr(env.manager, "_stop_gate", observed_gate)
        pending = asyncio.create_task(env.manager.stop_browser(timeout_s=0.3))
        pending.add_done_callback(lambda _: gate_or_done.set())
        async with asyncio.timeout(1):
            await gate_or_done.wait()
        assert not pending.done(), f"stop already finished: {pending.result()}"
        assert (env.root / "stopping.lock").exists(), "notification without a physical gate"
        with pytest.raises(TransportDownError):
            await chrome_cdp.open_tabs([])
        assert not (await pending)["ok"] and not env.events
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        release.set()
        await active
    assert not (env.root / "stopping.lock").exists()
    assert (await env.manager.stop_browser())["ok"]


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
@pytest.mark.parametrize("publication_error", [False, True])
async def test_worker_owns_registration_and_settles_dequeued_read(managed, monkeypatch, publication_error):
    monkeypatch.setenv("CHROME_CHALLENGE_HANDOFF_S", "60")
    manager = managed.manager
    opened = []

    @asynccontextmanager
    async def page(url, *args, **kwargs):
        opened.append(url)
        try:
            yield SimpleNamespace(url=url)
        finally:
            managed.events.append("tab")

    async def reveal(page):
        return False

    async def read(page):
        return {"challenge": "wall"}

    def request():
        return browser_handoff.read_with_handoff(
            url="https://shop.test/product",
            wait_ms=0,
            scope="client",
            operation="op",
            read=read,
            challenge=lambda data: data["challenge"],
            allowed_hosts={"shop.test"},
        )

    monkeypatch.setattr(chrome_cdp, "open_page", page)
    monkeypatch.setattr(chrome_cdp, "reveal_owned_page", reveal)
    try:
        _, expiry = await request()
        assert expiry
        if publication_error:
            publish = manager._Operation.publish

            def fail_return_to_active(op, handoff_until=None):
                if op.task is asyncio.current_task() and op.identity and handoff_until is None:
                    raise OSError("registration unavailable")
                publish(op, handoff_until)

            monkeypatch.setattr(manager._Operation, "publish", fail_return_to_active)
            with pytest.raises(OSError, match="registration unavailable"):
                await asyncio.wait_for(request(), 2)
            assert not browser_handoff._leases
        else:
            assert len(manager.inspect_browser().public()["handoff_remaining_s"]) == 1
            assert (await asyncio.wait_for(request(), 2))[1] == expiry
        assert len(opened) == 1
    finally:
        await browser_handoff.close_handoffs()
    assert managed.events == ["tab"]
    assert not list(managed.root.glob("lease-*.json"))


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown", "R-MANAGED-LIFECYCLE.diagnostics")
async def test_retained_worker_releases_own_tab_before_browser_close(managed, monkeypatch):
    env = managed
    monkeypatch.setenv("CHROME_CHALLENGE_HANDOFF_S", "60")

    @asynccontextmanager
    async def page(url, *args, **kwargs):
        try:
            yield SimpleNamespace(url=url)
        finally:
            env.events.append("tab")

    async def reveal(page):
        return False

    async def blocked(page):
        return {"challenge": "wall"}

    monkeypatch.setattr(chrome_cdp, "_playwright_page", page)
    monkeypatch.setattr(chrome_cdp, "reveal_owned_page", reveal)
    try:
        _, retained = await browser_handoff.read_with_handoff(
            url="https://shop.test/private-query",
            wait_ms=0,
            scope="client",
            operation="op",
            read=blocked,
            challenge=lambda data: data["challenge"],
            allowed_hosts={"shop.test"},
        )
        assert retained
        report = env.manager.inspect_browser().public()
        assert report["owned"] and report["pid"] == env.main.pid and report["age_s"] >= 34
        assert len(report["handoff_remaining_s"]) == 1 and 0 < report["handoff_remaining_s"][0] <= 60
        assert "private-query" not in json.dumps(report) and env.exe not in json.dumps(report)
        assert (await env.manager.stop_browser(timeout_s=2))["ok"]
        assert env.events == ["tab", "close"] and not browser_handoff._leases
    finally:
        await browser_handoff.close_handoffs()


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform")
def test_windows_tcp_ownership_requires_exact_loopback_and_connected_peer():
    from mcp_core import lifecycle

    def row(pid, state, port, remote, addr=0x0100007F):
        return struct.pack("<6I", state, addr, socket.htons(port), addr, socket.htons(remote), pid)

    listen = row(41, 2, 9222, 0)
    connected = row(41, 5, 9222, 53999)
    data = struct.pack("<I", 2) + listen + connected
    assert lifecycle._windows_owns(data, 41, 9222, 53999)
    assert not lifecycle._windows_owns(data, 42, 9222, None)
    assert not lifecycle._windows_owns(data, 41, 9222, 54000)
    assert not lifecycle._windows_owns(data[:4] + row(41, 2, 9222, 0, 0) + connected, 41, 9222, 53999)
    assert not lifecycle._windows_owns(data[:4] + listen + row(40, 5, 9222, 53999), 41, 9222, 53999)


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform")
def test_macos_lsof_requires_exact_owner_and_peer():
    from mcp_core import lifecycle

    output = "p41\nfcwd\nf8\nn127.0.0.1:9222\nTST=LISTEN\nf9\nn127.0.0.1:9222->127.0.0.1:35312\nTST=ESTABLISHED\n"
    assert lifecycle._darwin_owns(output, 41, 9222, 35312)
    assert not lifecycle._darwin_owns(output, 43, 9222, 35312)
    assert not lifecycle._darwin_owns(output, 41, 9222, 35313)
    assert not lifecycle._darwin_owns(output.replace("127.0.0.1", "0.0.0.0"), 41, 9222, None)


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform")
def test_linux_listener_inodes_must_belong_to_verified_process():
    from mcp_core import lifecycle

    rows = [
        "0: 0100007F:2406 00000000:0000 0A 0:0 00:0 0 1000 0 321",
        "1: 0100007F:2406 0100007F:8040 01 0:0 00:0 0 1000 0 456",
    ]
    assert lifecycle._linux_owns(rows, {321, 456}, 9222, 32832)
    assert not lifecycle._linux_owns(rows, {456}, 9222, None)
    assert not lifecycle._linux_owns(rows, {321}, 9222, 32832)
    assert not lifecycle._linux_owns(rows, {321, 456}, 9222, 32833)


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
@pytest.mark.parametrize(
    "url",
    [
        "ws://outside.invalid:9222/devtools/browser/123",
        "ws://127.0.0.1:9223/devtools/browser/123",
        "ws://localhost:9222/devtools/page/123",
        "ws://127.0.0.1:9222@outside.invalid/devtools/browser/123",
    ],
)
def test_browser_close_rejects_untrusted_advertised_socket(url):
    from mcp_core.transport import lifecycle

    safe = "ws://127.0.0.1:9222/devtools/browser/ced96c9e-0b60-4ec6-b0d2-7f3328e586ba"
    assert lifecycle._browser_url({"webSocketDebuggerUrl": safe}, 9222) == safe
    with pytest.raises(ValueError):
        lifecycle._browser_url({"webSocketDebuggerUrl": url}, 9222)


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_process_cleanup_stops_only_a_verified_orphan_from_the_preview(managed):
    from mcp_core.transport import cleanup

    env = managed
    assert not cleanup.plan_cleanup(artifacts=False).public()["candidates"]
    data = json.loads(env.record.read_bytes())
    data["launcher_pid"] = 56789
    env.record.write_text(json.dumps(data), encoding="utf-8")
    preview = cleanup.plan_cleanup(artifacts=False)
    assert preview.public()["candidates"] == 1 and preview.public()["browser"]["orphaned"]
    assert not env.events
    env.bound = False
    assert not (await cleanup.apply_cleanup(preview))["ok"]
    assert not env.events
    env.bound = True
    assert (await cleanup.apply_cleanup(cleanup.plan_cleanup(artifacts=False)))["ok"]
    assert env.events == ["close"]


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
async def test_explicit_stop_on_fallback_requires_consistent_port_and_pid_metadata(managed, monkeypatch):
    env = managed
    monkeypatch.setattr(chrome_cdp, "CDP_PORT", 9231)
    monkeypatch.setattr(chrome_cdp, "_active_fallback_port", 9231)
    env.gone = True
    assert not (await env.manager.stop_browser())["ok"]
    env.gone = False
    env.born += 10
    assert (await chrome_cdp.start_browser())["ok"]
    env.main = replace(env.main, argv=tuple(env.child.args), created_us=env.born)
    env.records[:] = [env.main]
    assert cdp_port.read_persisted_port(env.profile) == 9231
    assert cdp_port.write_persisted_port(env.profile, 9231, pid=72123)
    assert not (await env.manager.stop_browser())["ok"] and not env.events
    assert cdp_port.write_persisted_port(env.profile, 9231, pid=env.main.pid)
    assert (await env.manager.stop_browser())["ok"]
    assert not cdp_port.port_file_path(env.profile).exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
async def test_authority_cannot_be_redirected_to_a_daily_profile_via_record(managed):
    env = managed
    data = json.loads(env.record.read_bytes())
    data["argv"][3] = "--user-data-dir=other-chrome"
    env.records[0] = replace(env.main, argv=tuple(data["argv"]))
    env.record.write_text(json.dumps(data), encoding="utf-8")
    assert not (await env.manager.stop_browser())["ok"] and not env.events


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform")
def test_windows_inventory_uses_kernel_birth_not_a_rounded_cim_timestamp(monkeypatch):
    from mcp_core import lifecycle as native

    born = 1_700_000_000_123_456
    row = {
        "pid": 72100,
        "parent": 102,
        "args": "chrome.exe",
        "exe": "chrome.exe",
        "ticks": 116444736000000000 + (born // 1000 * 1000) * 10,
    }
    monkeypatch.setattr(native, "_system_output", lambda *args, **kwargs: json.dumps([row]))
    monkeypatch.setattr(native, "_windows_argv", lambda text: (text,))
    monkeypatch.setattr(native, "birth_us", lambda pid: born)
    (snapshot,) = native._windows_browsers(row["pid"])
    assert snapshot.created_us == born


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform")
def test_darwin_fallback_requires_pinned_identity_and_never_signals_a_pid(monkeypatch):
    from mcp_core import lifecycle as native

    observed = []
    token = object()
    proc = native.Process(
        72100,
        100,
        "chrome",
        ("chrome", "--remote-debugging-address=127.0.0.1", "--ru-marketplace-instance=" + "a" * 32),
        100,
    )
    monkeypatch.setattr(native.sys, "platform", "darwin")
    monkeypatch.setattr(native, "_darwin_token", lambda process: token)
    monkeypatch.setattr(native, "_darwin_signal", lambda bound, force: observed.append((bound, force)))
    native.signal_tree((proc,), force=True)
    assert observed == [(token, True)]


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
async def test_registration_does_not_claim_an_existing_custom_profile(isolated, monkeypatch):
    from mcp_core import lifecycle as native

    monkeypatch.setattr(native, "birth_us", lambda pid: isolated.born)
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: isolated.profile.parent / "Dedicated")
    isolated.root.mkdir()
    assert (await chrome_cdp.start_browser())["ok"]
    assert not list(isolated.root.iterdir())


@pytest.mark.req("R-MANAGED-LIFECYCLE.shutdown")
async def test_first_launch_holds_operation_lease_during_the_readiness_wait(isolated, monkeypatch):
    from mcp_core import lifecycle as native
    from mcp_core.transport import lifecycle as manager

    seen = []

    async def ready(timeout_s):
        seen.append(manager._leases(isolated.root).active)
        return CdpPortState.READY

    monkeypatch.setattr(native, "birth_us", lambda pid: isolated.born)
    monkeypatch.setattr(chrome_cdp, "_wait_for_cdp_port", ready)
    assert (await chrome_cdp.start_browser())["ok"]
    assert seen == [1] and not manager._leases(isolated.root).active


@pytest.mark.req("R-MANAGED-LIFECYCLE.ownership")
async def test_no_stop_authority_over_a_foreign_child_or_renamed_data(managed):
    env = managed
    env.records.append(
        replace(
            env.main, pid=72431, parent=env.main.pid, argv=(env.exe, "--type=unknown", f"--user-data-dir={env.profile}")
        )
    )
    assert not env.manager.inspect_browser().owned
    env.records.pop()
    assert cdp_port.write_persisted_port(env.profile, 9222, pid=env.main.pid)
    path = cdp_port.port_file_path(env.profile)
    data = json.loads(path.read_bytes())
    data["foreign"] = "do not delete"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert not (await env.manager.stop_browser())["ok"]
    assert path.exists() and not env.events


@pytest.mark.req("R-MANAGED-LIFECYCLE.diagnostics")
def test_local_doctor_distinguishes_ownership_from_cdp_responsiveness(managed, monkeypatch):
    from mcp_core import doctor
    from mcp_core.transport import cleanup

    monkeypatch.setattr(cleanup, "_checkout", lambda: None)
    monkeypatch.setattr(cleanup, "_temp_root", lambda: None)
    report = doctor.run_doctor(
        profile_dir=managed.profile, env={}, cdp_probe_fn=lambda h, p: CdpProbe(CdpPortState.HELD)
    )
    browser = report.cleanup["browser"]
    assert browser["owned"] and browser["responsive"] is False
    assert "unresponsive" in doctor.format_doctor_text(report)
    assert not managed.events


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform", "R-MANAGED-LIFECYCLE.ownership")
def test_windows_one_snapshot_and_only_verified_tree_needs_owner_proof(managed, monkeypatch):
    """A busy desktop must not turn one snapshot into a CIM method invocation per browser."""
    native = managed.native
    main = managed.main
    helper = replace(main, pid=72300, parent=main.pid, argv=(main.executable, "--type=renderer"))
    rows = [replace(main, pid=73000 + i, argv=(main.executable, "--user-data-dir=other")) for i in range(128)]
    rows.extend([helper, main])  # A child may occur before its parent in the system snapshot.
    queries, checked, owners = [], [], []

    def snapshot(cmd, **kwargs):
        queries.append(cmd[-1])
        if "Invoke-CimMethod" in cmd[-1] or "GetOwnerSid" in cmd[-1]:
            raise TimeoutError("per-process CIM timed out")
        return json.dumps(
            [
                {
                    "pid": item.pid,
                    "exe": item.executable,
                    "args": list(item.argv),
                    "parent": item.parent,
                    "ticks": 116444736000000000 + 10 * item.created_us,
                }
                for item in rows
            ]
        )

    def born(pid):
        checked.append(pid)
        return main.created_us

    def owner(tree):
        owners.append(tuple(item.pid for item in tree))
        return True

    monkeypatch.setattr(native.sys, "platform", "win32")
    monkeypatch.setattr(native, "_system_output", snapshot)
    monkeypatch.setattr(native, "_windows_argv", tuple)
    monkeypatch.setattr(native, "browser_processes", lambda *args: tuple(native._windows_browsers(*args)))
    monkeypatch.setattr(native, "birth_us", born)
    monkeypatch.setattr(native, "windows_tree_owned", owner)
    report = managed.manager.inspect_browser()
    assert report.owned and report.tree == (main, helper)
    assert len(queries) == 1 and "Get-CimInstance" in queries[0]
    assert str(managed.profile) not in queries[0] and str(main.pid) not in queries[0]
    assert set(checked) <= {main.pid, helper.pid, os.getpid()} and helper.pid in checked
    assert owners == [(main.pid, helper.pid)]
    rows[0] = replace(rows[0], argv=(main.executable, "--user-data-dir", str(managed.profile)))
    assert managed.manager.inspect_browser().state == "profile-busy"
    rows[0] = replace(rows[0], argv=())
    assert not managed.manager.inspect_browser().owned


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform", "R-MANAGED-LIFECYCLE.ownership")
@pytest.mark.parametrize("denied", [False, True])
async def test_windows_changed_or_unreadable_tree_owner_refuses_stop(managed, monkeypatch, denied):
    def ownership(tree):
        if denied:
            raise PermissionError("private")
        return False

    monkeypatch.setattr(managed.native.sys, "platform", "win32")
    monkeypatch.setattr(managed.native, "windows_tree_owned", ownership)
    result = await managed.manager.stop_browser()
    assert not result["ok"] and not managed.events and managed.record.exists()
    assert "private" not in str(result)


@pytest.mark.req("R-MANAGED-LIFECYCLE.platform", "R-MANAGED-LIFECYCLE.ownership")
def test_windows_crash_reporter_is_only_a_direct_exact_profile_child(managed, monkeypatch):
    monkeypatch.setattr(managed.native.sys, "platform", "win32")
    main = managed.main
    helper = replace(
        main,
        pid=72300,
        parent=main.pid,
        created_us=main.created_us + 1,
        argv=(main.executable, "--type=crashpad-handler", f"--user-data-dir={managed.profile}"),
    )
    managed.records.append(helper)
    assert managed.manager.inspect_browser().tree == (main, helper)
    for changed in (
        replace(helper, parent=1234),
        replace(helper, created_us=main.created_us - 1),
        replace(helper, executable="different"),
        replace(helper, argv=(*helper.argv, "--type=renderer")),
    ):
        managed.records[-1] = changed
        assert managed.manager.inspect_browser().state == "profile-busy"
    managed.records[-1] = replace(helper, argv=helper.argv[:2])
    assert managed.manager.inspect_browser().tree == (main,)
