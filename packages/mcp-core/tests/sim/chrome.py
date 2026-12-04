"""Disposable Chrome lifecycle with a fail-before-spawn isolation guard.

START_MODULE_CONTRACT
PURPOSE: Launch and identify only a fresh-profile, free-port Chrome mapped entirely to the fixture listener.
SCOPE: Test process settings, launch argument checks, bounded raw-CDP identity probe and exact spawned-tree cleanup.
DEPENDS: mcp_core.transport.chrome_cdp, mcp_core.process; pytest; stdlib asyncio,json,pathlib,socket,subprocess.
LINKS: M-CDP-SIM, M-CHROME-CDP, R-CDP-SIM-INFRA.isolation, R-CDP-SIM-INFRA.flags.
END_MODULE_CONTRACT
START_MODULE_MAP
  free_port: Reserve then release a loopback port, never 9222.
  simulator_flags: Map every hostname to the fixture server and turn off background traffic/proxies.
  check_launch: Refuse missing/overridden isolation switches before Popen or browser navigation.
  SimulatorChrome: Identify the real browser over CDP, keep its stderr for launch_report, reap only the process tree returned by its launch,
    and delete its profile once that tree lets go of the files.
  assert_targets_settle: Poll the page targets until they match the scenario's start; fail after 12 seconds.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import subprocess
import time
from pathlib import Path

from mcp_core.process import terminate_process_tree
from mcp_core.transport import chrome_cdp

from .fixture_server import FixtureServer

# START_BLOCK_LAUNCH_GUARDS


def free_port() -> int:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    assert port != 9222, "the simulator must never use the operator's CDP port"
    return port


def simulator_flags(server_port: int) -> tuple[str, ...]:
    return (
        f"--host-resolver-rules=MAP * 127.0.0.1:{server_port}",
        "--ignore-certificate-errors",
        "--enable-automation",  # Enables Browser.getBrowserCommandLine; no UA/fingerprint override.
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-sync",
        "--metrics-recording-only",
        "--no-pings",
        "--no-proxy-server",
        "--disable-quic",
    )


# START_CONTRACT: check_launch
# PURPOSE: Fail closed before process spawn or navigation, including under Python -O.
# INPUTS: Actual Chrome argv and the fresh session's exact profile/CDP/HTTPS endpoints.
# OUTPUTS: None for isolated arguments; AssertionError for missing or conflicting isolation switches.
# SIDE_EFFECTS: None; never starts Chrome or opens a socket.
# END_CONTRACT: check_launch
def check_launch(args: list[str], *, profile: Path, port: int, server_port: int) -> None:
    """Check actual Popen/CDP arguments, not merely the intended extra_flags tuple."""
    # These are launch safety checks, not optimizable test assertions.
    if port == 9222 or not profile.is_absolute():
        raise AssertionError("unsafe simulator endpoint/profile")
    switches = {
        "--remote-debugging-port=": str(port),
        "--remote-debugging-address=": "127.0.0.1",
        "--user-data-dir=": str(profile),
        "--host-resolver-rules=": f"MAP * 127.0.0.1:{server_port}",
    }
    for prefix, value in switches.items():
        if [arg for arg in args if arg.startswith(prefix)] != [prefix + value]:
            raise AssertionError(f"unsafe simulator launch: {prefix}")
    for flag in (*simulator_flags(server_port)[1:], "--headless=new"):
        if flag not in args:
            raise AssertionError(f"missing simulator isolation flag: {flag}")
    if any(arg.startswith(("http://", "https://")) for arg in args):
        raise AssertionError("Chrome must start on about:blank")


# END_BLOCK_LAUNCH_GUARDS
# START_BLOCK_CHROME_LIFECYCLE


class SimulatorChrome:
    def __init__(self, server: FixtureServer, profile: Path, port: int) -> None:
        self.server = server
        self.profile = profile.resolve()
        self.port = port
        self.process: subprocess.Popen | None = None
        self.spawned_at = 0.0
        if self.port == 9222 or self.profile.exists():
            raise AssertionError("simulator needs a new profile and a non-9222 port")

    def spawn(self, args: list[str], **kwargs: object) -> subprocess.Popen:
        check_launch(args, profile=self.profile, port=self.port, server_port=self.server.port)
        if self.process is not None:
            raise AssertionError("a simulator session launches exactly one Chrome")
        # The production launcher discards Chrome's output. Keep stderr in the
        # session folder so a launch that never answers CDP can say why.
        with self.stderr_path.open("wb") as stderr:
            self.process = subprocess.Popen(args, **{**kwargs, "stderr": stderr})
        self.spawned_at = time.monotonic()
        return self.process

    @property
    def stderr_path(self) -> Path:
        return self.profile.parent / "chrome-stderr.log"

    def launch_report(self) -> str:
        """Chrome's exit state and the end of its stderr, for a failed launch message."""
        if self.process is None:
            return "Chrome was never spawned"
        code = self.process.poll()
        state = "is still running" if code is None else f"exited with code {code}"
        state += f" {time.monotonic() - self.spawned_at:.1f} s after launch"
        try:
            tail = self.stderr_path.read_bytes()[-2000:].decode("utf-8", "replace").strip()
        except OSError as exc:
            tail = f"<unreadable: {exc}>"
        return f"Chrome {state}; stderr tail: {tail or '<empty>'}"

    async def verify_identity(self) -> None:
        assert self.process is not None and self.process.poll() is None, "simulator Chrome exited before CDP attached"
        assert chrome_cdp.CDP_PORT == self.port != 9222
        assert f"http://127.0.0.1:{self.port}" == chrome_cdp.CDP_URL
        browser_ws = await asyncio.to_thread(chrome_cdp._browser_ws_url)
        assert browser_ws, "simulator CDP returned no browser websocket"
        # A listener on the chosen port is not sufficient proof of ownership.
        # Verify Chrome's own argv before any marketplace-shaped navigation.
        async with asyncio.timeout(5):
            async with chrome_cdp._websockets.connect(browser_ws, open_timeout=3, proxy=None) as ws:
                await ws.send(json.dumps({"id": 1, "method": "Browser.getBrowserCommandLine"}))
                while True:
                    message = json.loads(await ws.recv())
                    if message.get("id") == 1:
                        assert "error" not in message, "Chrome could not report its simulator command line"
                        args = message["result"]["arguments"]
                        check_launch(args, profile=self.profile, port=self.port, server_port=self.server.port)
                        break

    async def targets(self) -> frozenset[str]:
        targets = await asyncio.to_thread(chrome_cdp._cdp_http_json, "/json/list", timeout_s=3)
        return frozenset(target["id"] for target in chrome_cdp._page_targets(targets))

    def _request_browser_close(self) -> None:
        """Ask the verified simulator Chrome to shut down cleanly via CDP Browser.close.

        Hard-killing Chrome 158 on Windows via TerminateProcess/taskkill alone can leave
        NetworkService/StorageService holding the CDP socket and profile cache handles
        in kernel rundown for >15 s. Requesting Browser.close first lets Chrome flush
        and exit its children cleanly before terminate_process_tree reaps any straggler.
        """
        if self.process is None or self.process.poll() is not None:
            return
        try:
            browser_ws = chrome_cdp._browser_ws_url()
        except Exception:
            return
        if not browser_ws:
            return

        async def _send_close() -> None:
            async with asyncio.timeout(3):
                async with chrome_cdp._websockets.connect(browser_ws, open_timeout=2, proxy=None) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                    try:
                        await asyncio.wait_for(ws.recv(), timeout=1.5)
                    except Exception:
                        pass

        try:
            asyncio.run(_send_close())
            self.process.wait(timeout=5)
        except Exception:
            pass

    def _wait_for_port_release(self, within_s: float = 5.0) -> None:
        """Wait boundedly for the OS kernel to tear down the simulator CDP listen socket."""
        deadline = time.monotonic() + within_s
        while True:
            with socket.socket() as connection:
                connection.settimeout(0.5)
                if connection.connect_ex(("127.0.0.1", self.port)) != 0:
                    return
            if time.monotonic() >= deadline:
                raise AssertionError(f"simulator CDP port still held after cleanup ({within_s:g} s)")
            time.sleep(0.1)

    def close(self) -> None:
        if self.process is not None:
            check_launch(self.process.args, profile=self.profile, port=self.port, server_port=self.server.port)
            # Ask the verified simulator browser to exit cleanly first, then run the
            # project's exact-PID tree reaper so no child survives even if Browser.close
            # failed or hung — never a chrome.exe-name kill or operator-profile scan.
            self._request_browser_close()
            terminate_process_tree(self.process)
            self.process.wait(timeout=10)
            self._wait_for_port_release()
            self._delete_released_files(within_s=25.0)

    def _delete_released_files(self, within_s: float = 25.0) -> None:
        """Delete the session subtree contents once the killed Chrome tree lets go of them.

        The simulator points TEMP/TMP/TMPDIR at the session folder (``profile.parent``),
        so Chrome and Playwright also create temporary files beside ``profile/``.
        Wait boundedly for every file in that session folder to be released before
        ``TemporaryDirectory.__exit__`` removes the empty directory.
        """
        session_dir = self.profile.parent
        deadline = time.monotonic() + within_s
        while True:
            try:
                if self.profile.exists():
                    shutil.rmtree(self.profile)
                self.stderr_path.unlink(missing_ok=True)
                if session_dir.exists():
                    for entry in list(session_dir.iterdir()):
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink(missing_ok=True)
                return
            except PermissionError as exc:
                if time.monotonic() >= deadline:
                    raise AssertionError(
                        f"killed simulator Chrome still holds {exc.filename} after {within_s:g} s"
                    ) from exc
                time.sleep(0.2)


async def assert_targets_settle(chrome, before: frozenset[str], within_s: float = 12.0) -> None:
    """The page targets return to ``before``: no scenario leaks or closes a tab.

    Target.closeTarget answers before /json/list drops the tab, so the list is polled.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within_s
    while (after := await chrome.targets()) != before and loop.time() < deadline:
        await asyncio.sleep(0.2)
    assert after == before, "scenario leaked or closed a browser target"


# END_BLOCK_CHROME_LIFECYCLE
