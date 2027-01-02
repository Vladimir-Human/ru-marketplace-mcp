"""Authenticated transport: drive the operator's own Chrome over CDP.

Threat model mitigations:
1. Dedicated ``CHROME_SCRAPING_PROFILE`` (never the operator's daily profile).
2. Localhost binding (``--remote-debugging-address=127.0.0.1``).
3. ``open_page`` http(s) scheme guard (no ``file:///``).
4. Caller-side host allowlists before navigation and on final URL.

No credentials are stored, read, or transmitted by this module. Binaries,
profiles, and window stealth resolve per platform (Windows / macOS / Linux).
"""
# START_MODULE_CONTRACT
# PURPOSE: Drive owned tabs in the operator's authenticated Chrome over CDP.
# SCOPE: Guarded provider dispatch; dedicated-profile autostart, fallback port reuse, Playwright/raw CDP, host policy, snapshots and opt-in Ozon OS identity.
# KEYWORDS: ignored close, repeated cancellation, late document refusal, child frame.
# DEPENDS: Optional Playwright and websockets; mcp_core.errors,url_policy; mcp_core.transport.cdp_budget,cdp_port,cdp_probe,lifecycle,providers,raw_targets; stdlib.
# LINKS: M-CHROME-CDP; M-CDP-PORT; M-BROWSER-LIFECYCLE; R-MANAGED-LIFECYCLE; M-CDP-PROBE; R-CDP-PORT-OWNER; R-CDP-PORT-FALLBACK; M-CDP-BUDGET; M-RAW-TARGETS; M-NAV-GUARD; M-URL-POLICY; M-BROWSER-HANDOFF; M-TRANSPORT; M-ERRORS; R-CDP-AUTOSTART-NEGATIVE-CACHE; R-CDP-HOST-PAUSE; R-CDP-NAV-TIMEOUT; R-CDP-REDIRECT-GUARD; R-OZON-CHROME-COMPAT; R-NAV-HOSTS.invariant; R-CDP-SIM-S4; M-PROVIDERS; R-BROWSER-PROVIDER; R-TRACING.stages.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PageLike: Specify the evaluate/url surface shared by both page implementations.
# is_navigation_context_loss: Recognize only the SDK error for an evaluation interrupted by navigation.
# _start_chrome_with_cdp: Spawn a dedicated-profile Chrome on loopback, off-screen only when asked.
# _wait_for_cdp_port: Bounded wait for a spawned Chrome to answer DevTools discovery.
# _unbound_reason: Name why the port stayed silent from the spawned process: hand-off (exit 0), failed start, or still running.
# _ensure_cdp_running: Serialize loopback-only autostart, bounded readiness wait and a short negative cache.
# _remembered_autostart_failure: Age-hinted message of a recent failed autostart, or None.
# cdp_port_conflict: Return port-conflict advice without attaching or autostarting.
# start_browser: Operator launch, visible by default, with a report instead of an exception.
# _hide_chrome_windows: Hide confirmed profile windows unless handoff guards exist.
# _windows_profile_match_expr: PowerShell regex for our --user-data-dir, quoted or bare, never a sibling.
# _CdpConnectTimeout: Preserve raw fallback while reporting a transport-down attach timeout.
# get_browser: Check DevTools readiness and autostart only on a free loopback port.
# _attach_browser: Attach Playwright, diagnose timeout tab counts and bound detach without shutdown.
# _cdp_http_json: Fetch and parse one CDP HTTP endpoint.
# _page_target_count: Count HTTP page targets or report an unavailable list.
# _page_targets: The page targets of a /json/list answer, in Chrome's order.
# get_context: Yield the attached browser's existing default context.
# NavBlocked: Carry rejected main-document status and final URL.
# probe_session: Return CDP reachability and raw-fallback diagnostics.
# _RawCdpPage: Correlate raw commands/events and expose evaluate/navigation; one command has one absolute deadline.
# _navigation_timeout_ms: Resolve a source/global initial-navigation budget; reject disabled or non-finite timeouts.
# _ws_netloc: Build the websocket netloc for one host and port, bracketing an IPv6 literal.
# capture_owned_viewport: Capture bounded JPEG pixels without DOM reads or disk writes.
# current_page_url: Refresh raw main-frame URL without extracting document content.
# reveal_owned_page: Best-effort foreground activation of only the owned target.
# _move_window_on_screen: Un-minimize a window and park it on-screen (shared with browser show).
# cdp_endpoint_status: Read /json/version and the page count without starting or driving Chrome.
# browser_status: Report CDP reachability, Chrome version, page count and window state.
# show_browser_window: Move the scraping Chrome window on-screen and activate the first or named target.
# open_tabs: Open pages in new tabs over browser-level CDP; never navigates or closes an existing tab.
# _validate_ozon_compat_url: Limit opt-in OS identity to exact HTTPS Ozon origins, initially and before handback.
# _windows_chrome_ua_override: Derive Windows OS presentation from Chrome's actual UA, preserving native brands/version.
# _raw_cdp_page: Keep the browser attached through bounded close confirmation, even on repeated cancellation.
# open_owned_popup: Open a raw-CDP popup from an owned page, attribute it by openerId and close only it.
# _raw_owned_popup: Live-budget hook; check the final host and latest main-document status before yielding.
# _acquire_navigation_permit: Take a navigation permit; an open host breaker is rate_limited.
# _new_tab: Claim a created target ID and close it if cancellation prevents handback.
# _playwright_page: Open, early-fail stalled 429s before commit, and shield/confirm tab closure on Playwright.
# _check_final_host: Enforce scheme and exact/suffix allowed-host policy.
# NavigationPolicyError: Report a final URL outside the caller's policy.
# open_page: Budget navigation, select transport and yield an owned page until cleanup.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import base64
import binascii
import http.client
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from mcp_core.errors import ConnectorError, ErrorCode, TransportDownError, raise_tool_error
from mcp_core.redact import redact_error_text
from mcp_core.tracing import span
from mcp_core.transport import cdp_port, lifecycle, nav_guard
from mcp_core.transport.cdp_budget import HostRefusingError, Slot, navigation_budget
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe, held_port_advice, probe_cdp_port
from mcp_core.transport.raw_targets import close_target

# Trusted page adapters share the navigation guards and budget, not the CDP dependencies.
async_playwright = None
with suppress(ImportError):
    from playwright.async_api import Browser, BrowserContext, Page
    from playwright.async_api import Error as _PlaywrightError
    from playwright.async_api import TimeoutError as _PlaywrightTimeoutError
    from playwright.async_api import async_playwright as _start_playwright

    async_playwright = _start_playwright

_websockets: Any = None
with suppress(ImportError):
    import websockets as _websockets


class PageLike(Protocol):
    """The connector surface shared by Playwright, raw CDP and trusted page adapters."""

    @property
    def url(self) -> str: ...

    async def evaluate(self, expression: str, arg: object = None) -> Any: ...


def is_navigation_context_loss(exc: Exception) -> bool:
    message = "Execution context was destroyed, most likely because of a navigation"
    return async_playwright is not None and isinstance(exc, _PlaywrightError) and message in str(exc)


_LOOPBACK_HOSTS = cdp_port.LOOPBACK_HOSTS
_port_from_env = cdp_port.port_from_env
_host_from_env = cdp_port.host_from_env
_url_host = cdp_port.url_host
_default_profile_dir = cdp_port.default_profile_dir


def _ws_netloc(host: str | None = None, port: int | None = None) -> str:
    """Build the CDP websocket netloc, bracketing IPv6 literals."""
    return f"{_url_host(CDP_HOST if host is None else host)}:{CDP_PORT if port is None else port}"


CDP_PORT = _port_from_env()
CDP_HOST = _host_from_env()
CDP_URL = f"http://{_url_host(CDP_HOST)}:{CDP_PORT}"
CDP_IS_LOOPBACK = CDP_HOST in _LOOPBACK_HOSTS
_PORT_STATE_LOCK = threading.Lock()
_active_fallback_port: int | None = None
SCRAPING_PROFILE = os.environ.get("CHROME_SCRAPING_PROFILE", str(_default_profile_dir()))

# Keep headed Chrome off-screen (Windows) or hidden (macOS) without changing its renderer fingerprint.
STEALTH = os.environ.get("CHROME_STEALTH", "1") != "0"

# Opt-in headless mode for Linux hosts with no display. Anti-bot systems detect
# headless Chrome readily, so this stays off by default.
HEADLESS = os.environ.get("CHROME_HEADLESS", "0") == "1"

# Owned challenge workers hold a guard throughout their lifecycle. Other reads
# must not hide a profile window while the operator is using a retained tab.
_HANDOFF_VISIBILITY_GUARDS: set[object] = set()


def _chrome_candidates() -> list[str]:
    """Chrome/Chromium executables to try, most preferred first."""
    override = os.environ.get("CHROME_BINARY")
    found: list[str] = [override] if override else []

    if sys.platform == "win32":
        # Windows env keys are case-insensitive, and "PROGRAMFILES(X86)" does not
        # exist in the upper-cased form ruff's SIM112 suggests — keep the real names.
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")  # noqa: SIM112
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")  # noqa: SIM112
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        found += [
            rf"{program_files}\Google\Chrome\Application\chrome.exe",
            rf"{program_files_x86}\Google\Chrome\Application\chrome.exe",
        ]
        if local_app_data:
            found.append(rf"{local_app_data}\Google\Chrome\Application\chrome.exe")
        found += [
            rf"{program_files}\Microsoft\Edge\Application\msedge.exe",
            rf"{program_files_x86}\Microsoft\Edge\Application\msedge.exe",
        ]
    elif sys.platform == "darwin":
        found += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
            resolved = shutil.which(name)
            if resolved:
                found.append(resolved)
        found += ["/usr/bin/google-chrome", "/usr/bin/chromium", "/snap/bin/chromium"]
    return [p for p in found if p]


_AUTOSTART_LOCK = asyncio.Lock()

# Avoid serializing a fan-out behind repeated slow failures. A ready endpoint always wins over this cache.
_AUTOSTART_FAILURE_TTL_S = 45.0
_autostart_failure: tuple[float, str] | None = None


def _clear_autostart_failure() -> None:
    """Forget a remembered autostart failure; every success does this."""
    global _autostart_failure
    _autostart_failure = None


def _remember_autostart_failure(msg: str) -> None:
    """Remember one failed autostart attempt together with its time."""
    global _autostart_failure
    _autostart_failure = (time.monotonic(), msg)


def _recent_autostart_failure() -> tuple[int, str] | None:
    """Age in whole seconds and message of a fresh failure, else ``None``."""
    if _autostart_failure is None:
        return None
    at, msg = _autostart_failure
    age = time.monotonic() - at
    if age >= _AUTOSTART_FAILURE_TTL_S:
        _clear_autostart_failure()
        return None
    return int(age), msg


def _remembered_autostart_failure() -> str | None:
    """The remembered failure with a path-free age hint, or ``None``."""
    recent = _recent_autostart_failure()
    if recent is None:
        return None
    age, msg = recent
    return f"{msg} — remembered autostart failure {age}s ago (retry window {int(_AUTOSTART_FAILURE_TTL_S)}s)"


def _autostart_failure_hint() -> str | None:
    """Only the age hint, so a masked error string can still name the memory."""
    recent = _recent_autostart_failure()
    if recent is None:
        return None
    age, _msg = recent
    return f"remembered autostart failure {age}s ago (retry window {int(_AUTOSTART_FAILURE_TTL_S)}s)"


def _probe_cdp_port(*, timeout_s: float = 3.0) -> CdpProbe:  # a starting Chrome answers slowly
    return probe_cdp_port(CDP_HOST, CDP_PORT, timeout_s=timeout_s)


_DEFAULT_PROBE_CDP_PORT = _probe_cdp_port


def _set_active_port(port: int, *, fallback: bool, expected_port: int | None = None) -> None:
    global CDP_PORT, CDP_URL, _active_fallback_port
    with _PORT_STATE_LOCK:
        if expected_port is not None and expected_port != CDP_PORT:
            return
        CDP_PORT, CDP_URL = port, f"http://{_url_host(CDP_HOST)}:{port}"
        _active_fallback_port = port if fallback else None


def _probe_active_cdp(*, timeout_s: float | None = None) -> CdpProbe:
    with _PORT_STATE_LOCK:
        host, current_port, fallback_port = CDP_HOST, CDP_PORT, _active_fallback_port
    probe_cur = _probe_cdp_port if timeout_s is None else (lambda: _probe_cdp_port(timeout_s=timeout_s))
    resolved_port, probe, is_fallback = cdp_port.resolve_ready_port(
        host,
        current_port,
        fallback_port,
        CDP_IS_LOOPBACK,
        SCRAPING_PROFILE,
        probe_cur,
        peer_timeout_s=3.0 if timeout_s is None else timeout_s,
        allow_persisted_lookup=_probe_cdp_port is _DEFAULT_PROBE_CDP_PORT,
    )
    if resolved_port != current_port:
        _set_active_port(resolved_port, fallback=is_fallback, expected_port=current_port)
    return probe


def cdp_port_conflict() -> str | None:
    """Return recovery advice only when the active port is held by non-CDP."""
    return held_port_advice(CDP_HOST, CDP_PORT) if _probe_active_cdp().state is CdpPortState.HELD else None


def _find_chrome() -> str | None:
    for candidate in _chrome_candidates():
        if Path(candidate).exists():
            return candidate
    return None


def _running_as_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


# Both launch paths retain this child under _AUTOSTART_LOCK through the port wait.
_last_spawn: Any = None


def _start_chrome_with_cdp(*, stealth: bool = STEALTH, extra_flags: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Spawn Chrome with remote debugging enabled and return ``(ok, detail)``."""
    global _last_spawn
    _last_spawn = None
    chrome = _find_chrome()
    if not chrome:
        return False, "Chrome/Chromium not found — set CHROME_BINARY to its full path"

    try:
        profile_dir = Path(SCRAPING_PROFILE)
        new_profile = lifecycle.prepare_profile(profile_dir)
    except OSError as exc:
        return False, f"unusable scraping profile {SCRAPING_PROFILE!r}: {exc}"

    args = [
        chrome,
        f"--remote-debugging-port={CDP_PORT}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
    ]
    if HEADLESS:
        args += ["--headless=new", "--disable-gpu"]
    elif stealth and sys.platform == "win32":
        args += ["--window-position=-32000,-32000", "--window-size=1280,720", "--start-minimized"]

    if sys.platform.startswith("linux") and _running_as_root():
        # Chrome refuses to run its sandbox as root, and containers routinely are.
        args.append("--no-sandbox")

    # Anchor to about:blank so Chrome survives the connector closing its last
    # tab — otherwise every call pays the full spawn + CDP-bind wait again.
    args.extend(extra_flags or (lifecycle.launch_marker(),))
    args.append("about:blank")

    try:
        if sys.platform == "win32":
            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: outlive this server.
            _last_spawn = subprocess.Popen(args, creationflags=0x00000008 | 0x00000200, close_fds=True)
        else:
            _last_spawn = subprocess.Popen(
                args,
                start_new_session=True,
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception as exc:
        return False, f"failed to spawn chrome: {exc}"
    lifecycle.record_launch(_last_spawn, profile_dir, CDP_HOST, CDP_PORT, new_profile=new_profile)
    return True, f"started chrome with profile {profile_dir}"


async def _wait_for_cdp_port(timeout_s: float) -> CdpPortState:
    """Wait for the Chrome just launched; until DevTools answers it is still starting (R-CDP-PORT-OWNER)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        await asyncio.sleep(0.4)
        if (await asyncio.to_thread(_probe_cdp_port)).state is CdpPortState.READY:
            await asyncio.sleep(0.6)  # grace: the page launcher lags the socket
            return CdpPortState.READY
    return CdpPortState.UNREACHABLE


def _unbound_reason(timeout_s: float) -> str:
    """Why the CDP port stayed silent after a launch, from what that Chrome did.

    Exit code 0 is Chrome's hand-off: a second Chrome on a profile another
    Chrome already holds passes its start to that one and quits (measured on
    Chrome 157, Windows: 0.1 s). Another code is a failed start; a process
    still alive holds the profile itself, so it is slow or the port is taken.
    Without a pollable process (a faked launch) the old guess is all we have.
    """
    endpoint = f"{_url_host(CDP_HOST)}:{CDP_PORT}"
    waited = f"{timeout_s:g}s"
    poll: Callable[[], int | None] | None = getattr(_last_spawn, "poll", None)
    if poll is None:
        return (
            f"Chrome started but CDP did not bind within {waited}; another Chrome may hold the profile "
            f"{SCRAPING_PROFILE} without remote debugging"
        )
    code = poll()
    if code is None:
        return (
            f"Chrome is running with the profile {SCRAPING_PROFILE}, but its remote debugging port "
            f"{endpoint} did not answer within {waited}; it may still be starting, or another program "
            f"may hold port {CDP_PORT}"
        )
    if code == 0:
        return (
            f"Chrome exited with code 0 and nothing answered on {endpoint}: most likely another Chrome "
            f"already holds the profile {SCRAPING_PROFILE} without remote debugging on that port (a second "
            "Chrome on one profile hands its start to the first and quits); close that Chrome and start again"
        )
    if code < 0:  # POSIX: killed by a signal
        shown = f"{code} (signal {-code})"
    elif code > 255:  # Windows NTSTATUS, e.g. 0xC0000005
        shown = f"{code} (0x{code:08X})"
    else:
        shown = str(code)
    return (
        f"Chrome exited with code {shown} before its remote debugging port {endpoint} answered: it "
        f"could not start with the profile {SCRAPING_PROFILE}"
    )


async def _launch_and_wait(
    state: CdpPortState, spawn_fn: Callable[[], tuple[bool, str]], timeout_s: float
) -> tuple[bool, str, bool]:
    """Resolve launch port (with loopback fallback), spawn Chrome, wait for READY, and persist."""
    previous = (CDP_PORT, _active_fallback_port)
    chosen, reason, is_held = await asyncio.to_thread(
        cdp_port.prepare_launch_port, state, CDP_HOST, CDP_PORT, CDP_IS_LOOPBACK, _active_fallback_port
    )
    if reason is not None:
        return False, reason, is_held
    if chosen is not None:
        _set_active_port(chosen, fallback=True)
    ok, msg = await asyncio.to_thread(spawn_fn)
    if not ok:
        if previous[0] != CDP_PORT:
            _set_active_port(previous[0], fallback=previous[1] is not None)
        return False, msg, False
    # The first launch creates its management directory after the outer lease check.
    with lifecycle.browser_operation():
        if await _wait_for_cdp_port(timeout_s) is CdpPortState.UNREACHABLE:
            return False, _unbound_reason(timeout_s), False
        used_fb = _active_fallback_port is not None and _active_fallback_port == CDP_PORT
        pid = getattr(_last_spawn, "pid", None)
        await asyncio.to_thread(cdp_port.sync_persisted_port, SCRAPING_PROFILE, CDP_PORT, CDP_HOST, used_fb, pid)
    return True, msg, False


@lifecycle.browser_call
async def _ensure_cdp_running(timeout_s: float = 12.0) -> tuple[bool, str]:
    """Ensure Chrome listens on loopback CDP, caching autostart failures briefly."""
    async with _AUTOSTART_LOCK:
        state = (await asyncio.to_thread(_probe_active_cdp)).state
        if state is CdpPortState.READY:
            _clear_autostart_failure()
            return True, "already running"
        remembered = _remembered_autostart_failure()
        if remembered is not None:
            return False, remembered
        ok, msg, is_held = await _launch_and_wait(state, _start_chrome_with_cdp, timeout_s)
        if not ok:
            if is_held:
                raise TransportDownError(msg)
            if CDP_IS_LOOPBACK:
                _remember_autostart_failure(msg)
            return False, msg
        if STEALTH and sys.platform == "win32":
            await asyncio.to_thread(_hide_chrome_windows)
        _clear_autostart_failure()
        return True, msg


@lifecycle.browser_call
async def start_browser(*, visible: bool = True) -> dict[str, Any]:
    """Start the scraping Chrome for a human, on-screen by default.

    A refused or failed start gets a report with ``reason`` set. A ready CDP
    endpoint is reused; a held default loopback port falls back when allowed.
    """
    report: dict[str, Any] = {
        "ok": False,
        "started": False,
        "already_running": False,
        "visible": visible,
        "off_screen": False,
        "host": CDP_HOST,
        "port": CDP_PORT,
        "profile": SCRAPING_PROFILE,
        "reason": None,
    }
    async with _AUTOSTART_LOCK:
        state = (await asyncio.to_thread(_probe_active_cdp)).state
        report.update(host=CDP_HOST, port=CDP_PORT)
        if state is CdpPortState.READY:
            _clear_autostart_failure()
            report.update(ok=True, already_running=True)
            return report
        # Explicit start ignores remembered autostart failures; hidden matches connector autostart.
        ok, msg, _is_held = await _launch_and_wait(
            state, lambda: _start_chrome_with_cdp(stealth=STEALTH and not visible), 12.0
        )
        report.update(host=CDP_HOST, port=CDP_PORT)
        if not ok:
            report["reason"] = msg
            return report
        off_screen = not visible and STEALTH and sys.platform == "win32"
        if off_screen:
            await asyncio.to_thread(_hide_chrome_windows)
        report.update(ok=True, started=True, off_screen=off_screen and not HEADLESS)
        _clear_autostart_failure()
        return report


def _windows_profile_match_expr(profile_marker: str) -> str:
    """PowerShell expression: the regex for our profile's --user-data-dir switch.

    The switch may be quoted (subprocess quotes a path with a space) and is
    anchored on a closing quote, a space or the end, so a sibling profile such
    as "Chrome-Scraping-2" is not matched. ``\\x22`` is the double quote, kept
    out of the command line PowerShell has to parse. The match stays inside
    PowerShell: a path with Cyrillic letters never crosses a console encoding.
    """
    escaped = profile_marker.replace("'", "''")
    return "('--user-data-dir=\\x22?' + [regex]::Escape('" + escaped + "') + '(\\x22|\\s|$)')"


def _scraping_profile_pids() -> set[int]:
    """PIDs of Chrome processes bound to *our* scraping profile (Windows, macOS).

    Any failure returns an empty set, which makes the caller hide nothing —
    leaving a scraping window visible beats hiding the operator's real browser.
    """
    # Keep the configured spelling on macOS. ``Path`` uses the host OS rules,
    # so converting a POSIX profile path while running the offline Windows
    # test suite would turn ``/Users/...`` into backslashes and miss the PID.
    profile_marker = SCRAPING_PROFILE if sys.platform == "darwin" else str(Path(SCRAPING_PROFILE))
    if sys.platform == "darwin":
        # Only the main browser process owns the app in System Events; the
        # renderer/GPU helpers carry the same --user-data-dir but no windows.
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                return set()
            # Anchor the profile path on a following space or end of line so
            # a sibling profile such as "Chrome-Scraping-2" is not matched.
            marker = re.compile(rf"--user-data-dir={re.escape(profile_marker)}(?:\s|$)")
            pids: set[int] = set()
            for line in proc.stdout.splitlines():
                if not marker.search(line) or "Helper" in line:
                    continue
                pid_str = line.strip().split(None, 1)[0]
                if pid_str.isdigit():
                    pids.add(int(pid_str))
            return pids
        except Exception:
            return set()
    if sys.platform != "win32":
        return set()
    try:
        # Edge is a valid scraping browser too (_chrome_candidates).
        ps_cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
            "| Where-Object { $_.CommandLine -match "
            + _windows_profile_match_expr(profile_marker)
            + " } | Select-Object -ExpandProperty ProcessId"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        return {int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()}
    except Exception:
        return set()


def _hide_chrome_windows() -> None:
    """Hide scraping-profile Chrome windows (Windows and macOS, best-effort).

    Only windows whose PID is confirmed to belong to the scraping profile are
    touched; ambiguity means do nothing.

    On macOS a new tab (even one created with ``background: true``) and a
    navigation both un-hide the app, so this runs after each of them. It hides
    the app the way ⌘H does — the window keeps its Space and never takes focus,
    which is what stops the desktop from switching mid-call.
    """
    if _HANDOFF_VISIBILITY_GUARDS:
        return
    if sys.platform == "darwin":
        for pid in _scraping_profile_pids():
            try:
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        'tell application "System Events" to set visible of '
                        f"(first process whose unix id is {pid}) to false",
                    ],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except Exception:
                continue
        return
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        target_pids = _scraping_profile_pids()
        if not target_pids:
            return

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        sw_hide = 0
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):  # pragma: no cover - Windows-only path
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in target_pids:
                user32.ShowWindow(hwnd, sw_hide)
            return True

        user32.EnumWindows(enum_proc(callback), 0)
    except Exception:
        return


def cdp_setup_hint() -> str:
    """Platform-appropriate one-liner for getting CDP running."""
    if sys.platform == "win32":
        return "run scripts/start_chrome_cdp.ps1 (PowerShell)"
    return "run scripts/start_chrome_cdp.sh"


class _CdpConnectTimeout(TransportDownError, RuntimeError):
    """Playwright's attach timed out; callers may still try raw CDP.

    Attaching waits for existing pages to initialize, so numerous or stalled
    tabs can exhaust the attach budget even when plain CDP commands work.
    """


@lifecycle.browser_context
@asynccontextmanager
async def get_browser() -> AsyncIterator[Browser]:
    """Connect to the operator's Chrome over CDP, auto-starting it if needed."""
    if async_playwright is None:
        raise TransportDownError("Playwright unavailable for Chrome CDP")
    state = (await asyncio.to_thread(_probe_active_cdp)).state
    if state is not CdpPortState.READY:
        # A HELD answer may be a Chrome another call is starting now: _ensure_cdp_running
        # probes again under the autostart lock, after that launch, and refuses a real holder.
        ok, _msg = await _ensure_cdp_running()
        if not ok:
            # The raw detail can leak an absolute profile path; only the failure age is safe.
            hint = _autostart_failure_hint()
            suffix = f"; {hint}" if hint else ""
            raise RuntimeError(
                f"CDP autostart failed (Chrome not reachable on {CDP_HOST}:{CDP_PORT} — {cdp_setup_hint()}){suffix}"
            )

    async with _attach_browser() as browser:
        yield browser


@lifecycle.browser_context
@asynccontextmanager
async def _attach_browser() -> AsyncIterator[Browser]:
    """Attach after readiness has been checked, without starting Chrome."""
    if async_playwright is None:
        raise TransportDownError("Playwright unavailable for Chrome CDP")
    async with async_playwright() as p:
        try:
            with span("cdp.attach"):
                browser = await p.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
        except _PlaywrightTimeoutError as exc:
            tabs = None
            try:
                async with asyncio.timeout(2.0):
                    tabs = await asyncio.to_thread(_page_target_count, path="/json/list", timeout_s=2.0)
            except Exception:
                pass
            detail = (
                f"{tabs} tabs are open in the scraping Chrome"
                if tabs is not None
                else "the open tab count could not be obtained"
            )
            raise _CdpConnectTimeout(
                f"Playwright attach to Chrome on {CDP_HOST}:{CDP_PORT} timed out after 10 s; {detail}. "
                "Close tabs it does not need and retry."
            ) from exc
        try:
            yield browser
        finally:
            # Detach, never close: this is the operator's browser. Bounded so a
            # wedged transport cannot hang teardown.
            try:
                await asyncio.wait_for(browser.close(), timeout=10.0)
            except Exception:
                pass


@asynccontextmanager
async def get_context() -> AsyncIterator[BrowserContext]:
    """Yield the profile's default context, cookies and all."""
    async with get_browser() as browser:
        contexts = browser.contexts
        if not contexts:
            raise RuntimeError(f"No browser contexts on CDP {CDP_URL}. Is Chrome running with --remote-debugging-port?")
        yield contexts[0]


# Main-document statuses that mean the navigation failed. Playwright resolves
# goto() for these instead of raising, so we must refuse to hand a block page or
# login wall to a parser as though it were data.
_NAV_FAIL_STATUSES = frozenset({401, 403, 407, 429, 500, 502, 503, 504})
# Self-clearing anti-bot checks answer the first request with a fail status and
# then reload the page by themselves: Ozon's JS check with 403, DNS's Qrator
# proof-of-work with 401 (#232). Only a status that survives this window is a
# block.
_ANTIBOT_RECHECK_STATUSES = frozenset({401, 403})
_ANTIBOT_RECHECK_S = 10.0
_TAB_OP_TIMEOUT_S = 25.0


class NavBlocked(RuntimeError):
    """A block/auth/error status came back for the main document.

    Carries status and final URL so connectors can surface a clean
    ``transport_down`` / ``rate_limited`` error instead of parsing a login wall.
    """

    def __init__(self, status: int | None, final_url: str = "") -> None:
        self.status = status
        self.final_url = final_url
        super().__init__(f"navigation blocked: HTTP {status}")


async def probe_session(*, timeout_s: float = 15.0) -> dict[str, object]:
    """Health-check the CDP session for diagnostics without raising."""
    state = (await asyncio.to_thread(_probe_active_cdp)).state
    result: dict[str, object] = {"host": CDP_HOST, "port": CDP_PORT, "is_loopback": CDP_IS_LOOPBACK}
    if state is CdpPortState.HELD:
        return dict(result, reachable=False, port_conflict=True, reason=held_port_advice(CDP_HOST, CDP_PORT))
    if state is CdpPortState.UNREACHABLE:
        result["reachable"] = False
        result["reason"] = f"nothing listening on {CDP_HOST}:{CDP_PORT}" + (
            " — autostart is loopback-only" if not CDP_IS_LOOPBACK else f" ({cdp_setup_hint()})"
        )
        return result
    try:
        async with asyncio.timeout(timeout_s):
            async with _attach_browser() as browser:
                result["reachable"] = True
                result["contexts"] = len(browser.contexts)
                result["reason"] = None
    except _CdpConnectTimeout:
        # Playwright cannot attach, but Chrome answers plain CDP — the session
        # is usable through the raw path, say so instead of claiming it is down.
        pages = _raw_page_count()
        result["reachable"] = True
        result["contexts"] = pages
        result["reason"] = (
            f"playwright attach timed out with {pages} tabs open; raw CDP answers. "
            "Close the tabs the scraping Chrome does not need."
        )
    except Exception as exc:
        result["reachable"] = False
        # The reason is an answer, not a log line: it reaches the operator and
        # the agent alike, so it is scrubbed before it is stored.
        result["reason"] = redact_error_text(f"{type(exc).__name__}: {str(exc)[:120]}")
    return result


# Raw CDP drives one tab directly when Playwright times out during attachment.

# START_BLOCK_NAVIGATION_TIMEOUT
_DEFAULT_NAV_TIMEOUT_MS = 20_000.0
# A Next.js page emits its data block (#__NEXT_DATA__) after the server-rendered
# markup; a late script on a stalled CDN can hold readyState at 'loading' with
# that markup already in the DOM (Citilink search, 2026-11-16).
_DOM_PARSED_JS = (
    "document.readyState === 'interactive' || document.readyState === 'complete' "
    "|| document.getElementById('__NEXT_DATA__') !== null"
)
_UNPARSED_MSG = "the page committed, but its HTML was still being parsed when the navigation timeout ran out"


def _navigation_timeout_ms(value: float | None) -> float:
    """Resolve one finite positive budget; zero would disable Playwright's timeout."""
    name = "navigation_timeout_ms"
    candidate: float | str
    if value is None:
        name = "CHROME_NAV_TIMEOUT_MS"
        candidate = os.environ.get(name, str(_DEFAULT_NAV_TIMEOUT_MS))
    else:
        candidate = value
    try:
        timeout_ms = float(candidate)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a finite positive number of milliseconds") from None
    if isinstance(candidate, bool) or not math.isfinite(timeout_ms) or timeout_ms <= 0 or timeout_ms / 1000 <= 0:
        raise ValueError(f"{name} must be a finite positive number of milliseconds")
    return timeout_ms


# END_BLOCK_NAVIGATION_TIMEOUT

_RAW_CONNECT_TIMEOUT_S = 8.0
_RAW_MAX_FRAME_BYTES = max(
    64 * 1024, min(int(os.environ.get("CHROME_CDP_MAX_FRAME_BYTES", str(8 * 1024 * 1024))), 64 * 1024 * 1024)
)


# What a CDP HTTP read can raise: no answer (OSError, including URLError and
# timeouts), a broken HTTP exchange (HTTPException, e.g. IncompleteRead) or a
# body that is not JSON (ValueError).
_CDP_HTTP_ERRORS = (OSError, http.client.HTTPException, ValueError)


def _cdp_http_json(path: str, *, timeout_s: float = 5.0) -> Any:
    """GET one CDP HTTP endpoint and parse its JSON body.

    Raises one of ``_CDP_HTTP_ERRORS``; the caller decides what an unreachable
    endpoint means.
    """
    import urllib.request

    with urllib.request.urlopen(f"{CDP_URL}{path}", timeout=timeout_s) as resp:
        return json.loads(resp.read())


def _page_target_count(*, path: str, timeout_s: float) -> int | None:
    """Count HTTP-discovered page targets, distinguishing failure from zero tabs."""
    try:
        targets = _cdp_http_json(path, timeout_s=timeout_s)
    except _CDP_HTTP_ERRORS:
        return None
    if not isinstance(targets, list):
        return None
    return len(_page_targets(targets))


def _page_targets(targets: Any) -> list[dict[str, Any]]:
    """The page targets of a ``/json/list`` answer, in the order Chrome lists them."""
    if not isinstance(targets, list):
        return []
    return [target for target in targets if isinstance(target, dict) and target.get("type") == "page"]


def _raw_page_count() -> int:
    """Count page targets via the CDP HTTP endpoint (no websocket needed)."""
    return _page_target_count(path="/json", timeout_s=3) or 0


def _browser_ws_url() -> str | None:
    """The browser websocket URL, rewritten to the host we actually dial."""
    try:
        data = _cdp_http_json("/json/version", timeout_s=3)
    except _CDP_HTTP_ERRORS:
        return None
    if not isinstance(data, dict):
        return None
    ws = data.get("webSocketDebuggerUrl")
    if not isinstance(ws, str) or not ws.startswith("ws"):
        return None
    # The endpoint advertises its own loopback address even when we reached it
    # through CHROME_CDP_HOST — redial the host we know answers.
    parts = urlsplit(ws)
    return urlunsplit(parts._replace(netloc=_ws_netloc()))


def _evaluate_expression(expression: str, arg: object) -> str:
    """Wrap an expression the way Playwright's evaluate would run it.

    A string that parses to a function is invoked with ``arg``; anything else
    is evaluated as-is. The wrapper returns a promise either way, so the CDP
    call always runs with ``awaitPromise``.
    """
    arg_literal = json.dumps(arg, ensure_ascii=False) if arg is not None else "undefined"
    return (
        "(async () => { const __pw_fn = (" + expression + "); "
        "return typeof __pw_fn === 'function' ? await __pw_fn(" + arg_literal + ") : __pw_fn; })()"
    )


class _WsLike(Protocol):
    """The slice of a websockets client connection the raw page drives."""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str: ...


class _RawCdpPage:
    """A Playwright-Page-alike over one raw CDP websocket."""

    def __init__(self, ws: _WsLike, target_id: str) -> None:
        self._ws = ws
        self._target_id = target_id
        self._next_id = 0
        self._url = "about:blank"
        self._nav_guard: Any = None
        # Set by a caller that enabled Network events and knows the main frame:
        # the main document's last HTTP status is then noted from the events
        # any command reads while it waits (open_owned_popup).
        self._main_frame_id: str | None = None
        self._document_status: int | None = None

    @property
    def url(self) -> str:
        return self._url

    async def _send(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        """Send one CDP command and wait for its answer within one absolute deadline."""
        self._next_id += 1
        msg_id = self._next_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        payload = json.dumps({"id": msg_id, "method": method, "params": params or {}})
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError(f"CDP {method}: no answer within {timeout:.3f}s")
        await asyncio.wait_for(self._ws.send(payload), timeout=remaining)
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"CDP {method}: no answer within {timeout:.3f}s")
            raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            msg = json.loads(raw)
            if msg.get("id") != msg_id:
                self._note_event(msg)
                continue
            if "error" in msg:
                raise RuntimeError(f"CDP {method}: {msg['error']}")
            return msg.get("result") or {}

    async def _send_nowait(self, method: str, params: dict | None = None) -> None:
        """Write one CDP command without waiting for its answer."""
        self._next_id += 1
        payload = json.dumps({"id": self._next_id, "method": method, "params": params or {}})
        await asyncio.wait_for(self._ws.send(payload), timeout=_RAW_CONNECT_TIMEOUT_S)

    def _note_event(self, msg: dict) -> None:
        method = msg.get("method")
        if method == "Page.frameNavigated":
            frame = msg.get("params", {}).get("frame", {})
            if isinstance(frame, dict) and not frame.get("parentId"):
                self._url = frame.get("url") or self._url
        elif method == "Network.responseReceived" and self._main_frame_id:
            params = msg.get("params", {})
            if (
                isinstance(params, dict)
                and params.get("type") == "Document"
                and params.get("frameId") == self._main_frame_id
            ):
                status = (params.get("response") or {}).get("status")
                if isinstance(status, int) and not isinstance(status, bool):
                    self._document_status = status

    async def evaluate(self, expression: str, arg: object = None) -> Any:
        result = await self._send(
            "Runtime.evaluate",
            {
                "expression": _evaluate_expression(expression, arg),
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=60.0,
        )
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = (detail.get("exception") or {}).get("description") or detail.get("text") or "JS error"
            raise RuntimeError(f"page.evaluate failed: {str(text)[:300]}")
        return (result.get("result") or {}).get("value")

    async def goto_and_status(
        self, url: str, *, navigation_timeout_ms: float | None = None, wait_for_dom_parsed: bool = False
    ) -> int | None:
        """Return the last main-document status within one send-and-events deadline."""
        timeout_s = _navigation_timeout_ms(navigation_timeout_ms) / 1000
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        self._next_id += 1
        msg_id = self._next_id
        await asyncio.wait_for(
            self._ws.send(json.dumps({"id": msg_id, "method": "Page.navigate", "params": {"url": url}})),
            timeout=timeout_s,
        )
        statuses: list[int] = []
        nav_error: object = None
        main_frame: object = None
        nav_failed = False
        rechecking = committed = False
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            msg = json.loads(raw)
            if msg.get("id") == msg_id:
                if "error" in msg:
                    nav_error = msg["error"]
                main_frame = main_frame or (msg.get("result") or {}).get("frameId")
                nav_failed = nav_failed or "error" in msg or bool((msg.get("result") or {}).get("errorText"))
            method = msg.get("method", "")
            params = msg.get("params", {})
            if self._nav_guard is not None and await self._nav_guard.handle_message(method, params):
                break
            if method == "Network.responseReceived" and params.get("type") == "Document":
                # iframes report Document responses too. Only the main frame's
                # decides the verdict and the URL: a 200 iframe on a 403 block page
                # must not turn the block into data. The first document is the
                # main frame's, since an iframe needs a parent document to exist.
                frame_id = params.get("frameId")
                main_frame = main_frame or frame_id
                response = params.get("response", {})
                status = response.get("status")
                if isinstance(status, int) and (frame_id is None or frame_id == main_frame):
                    statuses.append(status)
                    self._url = response.get("url") or self._url
                    if wait_for_dom_parsed and status in _NAV_FAIL_STATUSES - _ANTIBOT_RECHECK_STATUSES:
                        break  # A 429 needs neither a commit nor a load/parse wait.
            elif method == "Page.frameNavigated":
                self._note_event(msg)
            frame = params.get("frame", {})
            if (not wait_for_dom_parsed and method == "Page.loadEventFired") or (
                wait_for_dom_parsed
                and method == "Page.frameNavigated"
                and not frame.get("parentId")
                and frame.get("id") == main_frame
                and statuses
            ):
                # A new tab's initial about:blank can deliver its load event after
                # Page.navigate was sent and before this navigation's main document.
                # That load is not ours: ending the wait there returns no status and
                # leaves the URL at about:blank, which the host check then refuses.
                # A navigation Chrome already reported as failed (errorText) has no
                # document to wait for; otherwise the deadline still bounds the wait.
                if not statuses and not nav_failed:
                    continue
                committed = True
                if statuses and statuses[-1] in _ANTIBOT_RECHECK_STATUSES and not rechecking:
                    rechecking = True
                    deadline = min(deadline, loop.time() + _ANTIBOT_RECHECK_S)
                    continue
                break
        if nav_error is not None:
            raise RuntimeError(f"CDP Page.navigate: {nav_error}")
        status = statuses[-1] if statuses else None
        if wait_for_dom_parsed and status not in _NAV_FAIL_STATUSES:
            if not committed:
                raise TimeoutError("CDP Page.navigate: main document did not commit")
            try:
                async with asyncio.timeout(max(0, deadline - loop.time())):
                    while not await self.evaluate(_DOM_PARSED_JS):
                        await asyncio.sleep(0.05)
            except TimeoutError as exc:
                raise TimeoutError(_UNPARSED_MSG) from exc
        return status

    async def close(self) -> None:
        if not self._target_id:
            return
        try:
            await asyncio.wait_for(
                close_target(self._send, self._target_id, timeout_s=_RAW_CONNECT_TIMEOUT_S), timeout=_TAB_OP_TIMEOUT_S
            )
        except Exception:
            pass


_MAX_HANDOFF_IMAGE_BYTES = 2 * 1024 * 1024


def _handoff_jpeg(encoded: Any) -> tuple[int, int]:
    """Read the encoded image dimensions, not CSS dimensions (which ignore DPR)."""
    encoded_limit = 4 * ((_MAX_HANDOFF_IMAGE_BYTES + 2) // 3)
    if not isinstance(encoded, str) or len(encoded) > encoded_limit:
        raise RuntimeError("CDP screenshot returned no image data within the size limit")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise RuntimeError("CDP screenshot returned invalid base64") from exc
    if not data or len(data) > _MAX_HANDOFF_IMAGE_BYTES:
        raise RuntimeError("CDP screenshot exceeds the bounded image size")
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise RuntimeError("CDP screenshot returned invalid JPEG data")
    offset = 2
    while offset < len(data) - 2:
        if data[offset] != 0xFF:
            break
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        # Stop before compressed image data; it cannot contain a frame header.
        if marker in (0xDA, 0xD9) or offset + 2 > len(data):
            break
        length = int.from_bytes(data[offset : offset + 2], "big")
        if length < 2 or offset + length > len(data) - 2:
            break
        # SOF markers exclude DHT (C4), JPG (C8), and DAC (CC).
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if length < 8:
                break
            height = int.from_bytes(data[offset + 3 : offset + 5], "big")
            width = int.from_bytes(data[offset + 5 : offset + 7], "big")
            components = data[offset + 7]
            if width > 0 and height > 0 and components > 0 and length == 8 + 3 * components:
                return width, height
            break
        offset += length
    raise RuntimeError("CDP screenshot returned invalid JPEG dimensions")


# START_CONTRACT: capture_owned_viewport
# PURPOSE: Capture a bounded current viewport from an already-owned browser page.
# INPUTS: Playwright or raw-CDP page; current finite viewport geometry.
# OUTPUTS: JPEG base64, MIME and real pixel dimensions; rejects invalid/oversized data.
# SIDE_EFFECTS: CDP metrics/screenshot commands and bounded session detach; no disk/DOM reads.
# END_CONTRACT: capture_owned_viewport
async def capture_owned_viewport(page: PageLike) -> dict[str, Any]:
    """Capture only the current owned viewport through CDP.

    This deliberately avoids DOM/content extraction and never writes the image
    to disk.  A bounded JPEG makes the result safe to pass to a vision model.
    """
    session: Any = None
    try:
        # One budget covers attach, metrics and capture, including event-heavy
        # raw-CDP streams whose individual recv timeout can otherwise restart.
        async with asyncio.timeout(_RAW_CONNECT_TIMEOUT_S):
            if isinstance(page, _RawCdpPage):
                send = page._send
            elif async_playwright is not None and isinstance(page, Page):
                session = await page.context.new_cdp_session(page)
                send = session.send
            else:
                raise TypeError("unsupported page implementation")
            metrics = await send("Page.getLayoutMetrics")
            viewport = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport") or {}
            dimensions = [viewport.get("clientWidth"), viewport.get("clientHeight")]
            offsets = [viewport.get("pageX", 0), viewport.get("pageY", 0)]
            if any(
                not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
                for value in dimensions + offsets
            ):
                raise RuntimeError("CDP returned invalid viewport geometry")
            width, height = viewport["clientWidth"], viewport["clientHeight"]
            x, y = offsets
            if not (0 < width <= 10000 and 0 < height <= 10000 and x >= 0 and y >= 0):
                raise RuntimeError("CDP returned invalid viewport geometry")
            scale = min(1.0, 1440 / width, 900 / height)
            for _attempt in range(2):
                result = await send(
                    "Page.captureScreenshot",
                    {
                        "format": "jpeg",
                        "quality": 70,
                        "fromSurface": True,
                        "captureBeyondViewport": False,
                        "clip": {"x": x, "y": y, "width": width, "height": height, "scale": scale},
                    },
                )
                encoded = result.get("data")
                image_width, image_height = _handoff_jpeg(encoded)
                if image_width <= 1440 and image_height <= 900:
                    return {
                        "image_data": encoded,
                        "mime_type": "image/jpeg",
                        "width": image_width,
                        "height": image_height,
                    }
                # CDP may multiply CSS clip dimensions by device pixel ratio.
                # Correct once using the real frame size, never guessed CSS DPR.
                scale *= min(1440 / image_width, 900 / image_height)
            raise RuntimeError("CDP screenshot exceeds the bounded pixel dimensions")
    finally:
        if session is not None:
            try:
                await asyncio.wait_for(session.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
            except Exception:
                pass


async def current_page_url(page: PageLike) -> str:
    """Refresh raw-CDP navigation state without reading document content."""
    if isinstance(page, _RawCdpPage):
        result = await page._send("Page.getFrameTree")
        url = result.get("frameTree", {}).get("frame", {}).get("url")
        if not isinstance(url, str) or not url:
            raise RuntimeError("CDP returned no current main frame URL")
        page._url = url
        return url
    return page.url


# The Windows stealth launcher parks the window far off-screen (left/top
# -32000). A window at or beyond this offset is parked, not merely behind
# another window, and no human can reach it.
_OFFSCREEN_LIMIT = -10000

# Where `browser show` puts the window, and how small a window may stay: a
# window too small to work in is resized to a usable one instead.
_SHOW_LEFT = 80
_SHOW_TOP = 40
_SHOW_MIN_WIDTH = 800
_SHOW_MIN_HEIGHT = 600
_SHOW_FALLBACK_WIDTH = 1280
_SHOW_FALLBACK_HEIGHT = 900


def _is_off_screen(bounds: Mapping[str, Any]) -> bool:
    """True when the window sits at the off-screen position the launcher uses."""
    left = bounds.get("left")
    top = bounds.get("top")
    if not isinstance(left, (int, float)) or isinstance(left, bool):
        left = 0
    if not isinstance(top, (int, float)) or isinstance(top, bool):
        top = 0
    return left <= _OFFSCREEN_LIMIT or top <= _OFFSCREEN_LIMIT


def _window_state(bounds: Mapping[str, Any]) -> str:
    """Name the window state an operator can act on: visible, off-screen, minimized."""
    if bounds.get("windowState") == "minimized":
        return "minimized"
    if _is_off_screen(bounds):
        return "off-screen"
    return "visible"


async def _move_window_on_screen(
    send: Callable[[str, dict[str, Any] | None], Awaitable[Any]],
    window_id: int,
    bounds: Mapping[str, Any],
    on_screen: Mapping[str, int],
    *,
    force: bool = False,
) -> bool:
    """Bring a browser window back where a human can see it.

    The window is un-minimized first: a minimized window reports no usable
    bounds and cannot be moved. Then it is parked at ``on_screen`` when it sits
    off-screen — the position the Windows stealth launcher uses.
    ``force`` moves a window that is already on screen as well, which is what
    an explicit "show this window" asks for.

    Returns True when the window was moved.
    """
    await send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}})
    if force or _is_off_screen(bounds):
        await send("Browser.setWindowBounds", {"windowId": window_id, "bounds": dict(on_screen)})
        return True
    return False


async def reveal_owned_page(page: PageLike) -> bool:
    """Best-effort reveal of the owned target's window, never all profile windows."""
    session: Any = None
    try:
        async with asyncio.timeout(_RAW_CONNECT_TIMEOUT_S):
            if isinstance(page, _RawCdpPage):
                send = page._send
                target_id = page._target_id
            elif async_playwright is not None and isinstance(page, Page):
                session = await page.context.new_cdp_session(page)
                send = session.send
                target_id = (await send("Target.getTargetInfo"))["targetInfo"]["targetId"]
            else:
                return False
            info = await send("Browser.getWindowForTarget", {"targetId": target_id})
            window_id = info["windowId"]
            await _move_window_on_screen(send, window_id, info.get("bounds", {}), {"left": 80, "top": 80})
            if async_playwright is not None and isinstance(page, Page):
                await page.bring_to_front()
            else:
                await send("Page.bringToFront")
            return True
    except Exception:
        return False
    finally:
        if session is not None:
            try:
                await asyncio.wait_for(session.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
            except Exception:
                pass


@lifecycle.browser_context
@asynccontextmanager
async def _browser_cdp_channel() -> AsyncIterator[_RawCdpPage]:
    """A browser-level CDP channel: commands that need no owned page.

    The same raw-CDP machinery the tab fallback uses, pointed at the browser's
    own websocket. No target is created, no tab is opened and no page is
    navigated: only browser-level commands are sent over it.
    """
    if _websockets is None:
        raise RuntimeError("the browser-level CDP commands need the 'websockets' package (cdp extra)")
    browser_ws = _browser_ws_url()
    if not browser_ws:
        await asyncio.to_thread(_probe_active_cdp, timeout_s=3.0)
        browser_ws = _browser_ws_url()
    if not browser_ws:
        raise RuntimeError(f"CDP endpoint on {CDP_HOST}:{CDP_PORT} returned no websocket URL")
    async with _websockets.connect(
        browser_ws, max_size=_RAW_MAX_FRAME_BYTES, open_timeout=_RAW_CONNECT_TIMEOUT_S
    ) as bws:
        yield _RawCdpPage(bws, "")


def _cdp_unavailable_reason(probe: CdpProbe) -> str:
    if probe.state is CdpPortState.HELD:
        return held_port_advice(CDP_HOST, CDP_PORT)
    return f"nothing answers on {CDP_HOST}:{CDP_PORT} ({probe.failure})"


def cdp_endpoint_status(*, timeout_s: float = 2.0) -> dict[str, Any]:
    """Read CDP version and tab count over HTTP, without attaching or autostarting."""
    probe = _probe_active_cdp(timeout_s=timeout_s)
    report: dict[str, Any] = {
        "reachable": False,
        "host": CDP_HOST,
        "port": CDP_PORT,
        "version": None,
        "page_targets": None,
        "reason": None,
    }
    if probe.state is not CdpPortState.READY:
        report["reason"] = _cdp_unavailable_reason(probe)
        return report
    report.update(reachable=True, version=probe.version)
    report["page_targets"] = _page_target_count(path="/json/list", timeout_s=timeout_s)
    if report["page_targets"] is None:
        report["reason"] = "the target list could not be read; the version above is live"
    return report


async def browser_status() -> dict[str, Any]:
    """Report CDP reachability, browser version, target count and window state."""
    probe = await asyncio.to_thread(_probe_active_cdp, timeout_s=3.0)
    report: dict[str, Any] = {
        "reachable": False,
        "host": CDP_HOST,
        "port": CDP_PORT,
        "version": None,
        "page_targets": 0,
        "window": "unknown",
        "reason": None,
    }
    if probe.state is not CdpPortState.READY:
        report.update(reason=_cdp_unavailable_reason(probe), port_conflict=probe.state is CdpPortState.HELD)
        return report
    report.update(reachable=True, version=probe.version)

    try:
        targets = _cdp_http_json("/json/list", timeout_s=3.0)
    except _CDP_HTTP_ERRORS as exc:
        # The endpoint answered, so the browser is up; only the tab list is
        # missing, and that must not hide the version we already have.
        report["page_targets"] = None
        report["reason"] = f"the target list could not be read ({type(exc).__name__})"
        return report
    pages = _page_targets(targets)
    report["page_targets"] = len(pages)
    if not pages:
        report["window"] = "no page target"
        return report

    try:
        async with _browser_cdp_channel() as channel:
            info = await channel._send("Browser.getWindowForTarget", {"targetId": pages[0].get("id")})
    except Exception as exc:
        # The facts above stand; only the window state is missing, and the
        # reason says so instead of pretending the window is fine.
        report["window"] = "unknown"
        report["reason"] = redact_error_text(
            f"the window state could not be read ({type(exc).__name__}: {str(exc)[:80]})"
        )
        return report
    bounds = info.get("bounds", {}) if isinstance(info, dict) else {}
    report["window"] = _window_state(bounds)
    report["bounds"] = bounds
    return report


def _show_bounds(bounds: Mapping[str, Any]) -> dict[str, int]:
    """The on-screen bounds for ``browser show``.

    A window that is already big enough keeps its size; a smaller one is
    resized to a size a human can log in with.
    """
    width = bounds.get("width")
    height = bounds.get("height")
    if (
        isinstance(width, int)
        and not isinstance(width, bool)
        and isinstance(height, int)
        and not isinstance(height, bool)
        and width >= _SHOW_MIN_WIDTH
        and height >= _SHOW_MIN_HEIGHT
    ):
        return {"left": _SHOW_LEFT, "top": _SHOW_TOP, "width": width, "height": height}
    return {
        "left": _SHOW_LEFT,
        "top": _SHOW_TOP,
        "width": _SHOW_FALLBACK_WIDTH,
        "height": _SHOW_FALLBACK_HEIGHT,
    }


@lifecycle.browser_call
async def show_browser_window(target_id: str | None = None) -> dict[str, Any]:
    """Bring the scraping Chrome window on-screen and activate a page target.

    Without ``target_id`` the first page target is shown; ``unblock`` passes
    the target of the tab it just opened so the human lands on that page.
    The window is un-minimized, moved on-screen (keeping its size when it is
    big enough to work in) and the target activated. No page is opened and no
    website is requested: only browser-level CDP commands are sent.
    """
    probe = await asyncio.to_thread(_probe_active_cdp, timeout_s=3.0)
    if probe.state is not CdpPortState.READY:
        held = probe.state is CdpPortState.HELD
        return {"ok": False, "reachable": False, "port_conflict": held, "reason": _cdp_unavailable_reason(probe)}
    if target_id is None:
        try:
            targets = _cdp_http_json("/json/list", timeout_s=3.0)
        except _CDP_HTTP_ERRORS as exc:
            return {
                "ok": False,
                "reachable": True,
                "reason": f"the target list could not be read ({type(exc).__name__})",
            }
        pages = _page_targets(targets)
        if not pages:
            return {
                "ok": False,
                "reachable": True,
                "reason": "the scraping Chrome has no page target to show",
            }
        target_id = pages[0].get("id")

    try:
        async with _browser_cdp_channel() as channel:
            info = await channel._send("Browser.getWindowForTarget", {"targetId": target_id})
            window_id = info["windowId"]
            bounds = info.get("bounds", {}) if isinstance(info, dict) else {}
            on_screen = _show_bounds(bounds)
            # Windows does not let a background process raise a window that is
            # already open behind others: moving and activating it leaves it
            # hidden. Restoring a minimized window does bring it up (seen live
            # on 2026-10-30), so an open window is minimized first.
            if bounds.get("windowState") != "minimized":
                await channel._send(
                    "Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "minimized"}}
                )
            await _move_window_on_screen(channel._send, window_id, bounds, on_screen, force=True)
            await channel._send("Target.activateTarget", {"targetId": target_id})
    except Exception as exc:
        # The browser answered but the window could not be moved: say why
        # instead of failing with a traceback in front of the operator.
        return {
            "ok": False,
            "reachable": True,
            "reason": redact_error_text(f"the window could not be moved ({type(exc).__name__}: {str(exc)[:80]})"),
        }
    return {
        "ok": True,
        "reachable": True,
        "target_id": target_id,
        "window_id": window_id,
        "bounds": on_screen,
    }


@lifecycle.browser_call
async def open_tabs(urls: list[str]) -> dict[str, Any]:
    """Open each URL in a new tab of the scraping Chrome, in order.

    Browser-level ``Target.createTarget`` only: no existing tab is navigated
    and none is closed, so whatever the operator had open stays as it was.
    A non-http(s) URL is refused outright (scheme guard), before any tab is
    opened, so an authenticated browser is never aimed at ``file:///``. Any
    other failure is a report that says how many tabs were opened before it,
    because those tabs stay open for the human.
    """
    for url in urls:
        low = (url or "").strip().lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            raise ValueError("open_tabs refuses a non-http(s) URL (scheme guard)")
    target_ids: list[str] = []
    try:
        async with _browser_cdp_channel() as channel:
            for url in urls:
                created = await channel._send("Target.createTarget", {"url": url})
                target_id = created.get("targetId") if isinstance(created, dict) else None
                if not isinstance(target_id, str) or not target_id:
                    raise RuntimeError(f"Target.createTarget returned no target id for {url}")
                target_ids.append(target_id)
    except Exception as exc:
        # Same contract as show_browser_window: the operator reads a reason,
        # not a traceback — and the reason is scrubbed before it is stored.
        return {
            "ok": False,
            "target_ids": target_ids,
            "reason": redact_error_text(
                f"opened {len(target_ids)} of {len(urls)} tab(s), then failed ({type(exc).__name__}: {str(exc)[:80]})"
            ),
        }
    return {"ok": True, "target_ids": target_ids, "reason": None}


_OZON_COMPAT_HOSTS = frozenset({"www.ozon.ru", "ozon.ru"})


def _validate_ozon_compat_url(url: str) -> None:
    """Keep the opt-in identity override on exact HTTPS Ozon origins only."""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _OZON_COMPAT_HOSTS
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Windows Chrome compatibility requires an exact HTTPS ozon.ru or www.ozon.ru origin")


def _windows_chrome_ua_override(browser_version: Mapping[str, Any]) -> dict[str, Any]:
    """Change only the OS presentation; keep Chrome's real version and brands.

    Browser.getVersion supplies the native UA, including its actual reduced or
    full Chrome version token. Chromium preserves native brands/fullVersionList
    and fullVersion when those optional metadata fields are omitted.
    """
    native_ua = browser_version.get("userAgent")
    product = browser_version.get("product")
    if not isinstance(native_ua, str) or not isinstance(product, str):
        raise RuntimeError("Browser.getVersion did not supply a consistent native Chrome user agent")
    product_match = re.fullmatch(r"(?:HeadlessChrome|Chrome)/(\d+)(?:\.\d+){3}", product)
    ua_match = re.search(r"\b(?:HeadlessChrome|Chrome)/(\d+)(?:\.\d+){3}\b", native_ua)
    if not product_match or not ua_match or product_match[1] != ua_match[1]:
        raise RuntimeError("Browser.getVersion did not supply a consistent native Chrome user agent")
    windows_ua, changed = re.subn(r"\([^)]*\)", "(Windows NT 10.0; Win64; x64)", native_ua, count=1)
    if not changed:
        raise RuntimeError("Browser.getVersion user agent has no platform component")
    return {
        "userAgent": windows_ua,
        "platform": "Win32",
        "userAgentMetadata": {
            "platform": "Windows",
            "platformVersion": "15.0.0",
            "architecture": "x86",
            "model": "",
            "mobile": False,
            "bitness": "64",
            "wow64": False,
        },
    }


# START_BLOCK_OWNED_NAVIGATION
def _create_target_params() -> dict[str, Any]:
    # Omit background on win32/headless (Chrome 158+ defers Page init/detach).
    bg = STEALTH and not HEADLESS and sys.platform != "win32"
    return {"url": "about:blank", "background": True} if bg else {"url": "about:blank"}


@lifecycle.browser_context
@asynccontextmanager
async def _raw_cdp_page(
    url: str,
    wait_ms: int,
    *,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
    allowed_hosts: Collection[str] | None = None,
) -> AsyncIterator[_RawCdpPage]:
    """Open a tab over raw CDP, mirroring open_page's guarantees."""
    if ozon_windows_compat:
        _validate_ozon_compat_url(url)
    timeout_ms = _navigation_timeout_ms(navigation_timeout_ms)
    if _websockets is None:
        raise RuntimeError("the raw-CDP fallback needs the 'websockets' package (cdp extra)")
    browser_ws = _browser_ws_url()
    if not browser_ws:
        raise RuntimeError(f"CDP endpoint on {CDP_HOST}:{CDP_PORT} returned no websocket URL")

    async with _websockets.connect(
        browser_ws, max_size=_RAW_MAX_FRAME_BYTES, open_timeout=_RAW_CONNECT_TIMEOUT_S
    ) as bws:
        browser = _RawCdpPage(bws, "")
        created = await browser._send("Target.createTarget", _create_target_params(), timeout=_RAW_CONNECT_TIMEOUT_S)
        target_id = created.get("targetId")
        if not isinstance(target_id, str) or not target_id:
            raise RuntimeError("CDP Target.createTarget returned no targetId")

        # Ownership starts at createTarget, before discovery or page attachment can fail.
        try:
            import urllib.request

            try:
                with urllib.request.urlopen(f"{CDP_URL}/json", timeout=3) as resp:
                    targets = json.loads(resp.read())
            except Exception as exc:
                raise RuntimeError(f"CDP target list unavailable: {exc}") from exc
            page_ws = next(
                (t.get("webSocketDebuggerUrl") for t in targets if isinstance(t, dict) and t.get("id") == target_id),
                None,
            )
            if not isinstance(page_ws, str) or not page_ws.startswith("ws"):
                raise RuntimeError("CDP target has no websocket URL")
            parts = urlsplit(page_ws)
            page_ws = urlunsplit(parts._replace(netloc=_ws_netloc()))

            async with _websockets.connect(
                page_ws, max_size=_RAW_MAX_FRAME_BYTES, open_timeout=_RAW_CONNECT_TIMEOUT_S
            ) as pws:
                page = _RawCdpPage(pws, target_id)
                await page._send("Page.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                await page._send("Network.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                await page._send("Runtime.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                if ozon_windows_compat:
                    version = await browser._send("Browser.getVersion", timeout=_RAW_CONNECT_TIMEOUT_S)
                    await page._send(
                        "Network.setUserAgentOverride",
                        _windows_chrome_ua_override(version),
                        timeout=_RAW_CONNECT_TIMEOUT_S,
                    )
                nav_options = {"wait_for_dom_parsed": True} if wait_for_dom_parsed else {}
                async with nav_guard.raw_guard(page, allowed_hosts=allowed_hosts):
                    with span("browser.navigate", fallback="timeout"):
                        status = await page.goto_and_status(url, navigation_timeout_ms=timeout_ms, **nav_options)
                if status in _NAV_FAIL_STATUSES:
                    raise NavBlocked(status, page.url)
                if wait_ms > 0:
                    await asyncio.sleep(wait_ms / 1000)
                if STEALTH and sys.platform in ("win32", "darwin"):
                    await asyncio.to_thread(_hide_chrome_windows)
                yield page
        finally:
            # Chrome can ignore a close. Keep one deadline through every cancellation until confirmed or exhausted.
            close = close_target(browser._send, target_id, timeout_s=_RAW_CONNECT_TIMEOUT_S)
            cleanup = asyncio.create_task(asyncio.wait_for(close, timeout=_TAB_OP_TIMEOUT_S))
            cancelled: asyncio.CancelledError | None = None
            while True:
                try:
                    await asyncio.shield(cleanup)
                    break
                except asyncio.CancelledError as exc:
                    if cleanup.cancelled():
                        raise
                    cancelled = cancelled or exc
                except Exception:
                    break
            if cancelled is not None:
                raise cancelled
            # Closing the tab un-hides the app again; tuck it away between calls.
            if STEALTH and sys.platform in ("win32", "darwin"):
                await asyncio.to_thread(_hide_chrome_windows)


_RAW_TARGET_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_POPUP_OPEN_TIMEOUT_S = 8.0
_POPUP_LOAD_TIMEOUT_S = 12.0
_POPUP_CLEANUP_TIMEOUT_S = 8.0
# How long cleanup keeps looking for a popup that has not shown up yet (an open
# that failed or was cancelled may still deliver one); each lookup is bounded
# by the shared cleanup deadline, not by this window.
_POPUP_ARRIVAL_GRACE_S = 1.0
_POPUP_DISCOVER_TIMEOUT_S = 3.0
_POPUP_CLOSE_TARGET_TIMEOUT_S = 2.0
_NAVIGATION_STATUS_JS = (
    "() => { const e = performance.getEntriesByType('navigation')[0];"
    " return e && typeof e.responseStatus === 'number' ? e.responseStatus : null; }"
)


async def _acquire_navigation_permit(host: str) -> Slot:
    """Take a navigation permit for ``host``; an open breaker is ``rate_limited``.

    R-CDP-HOST-PAUSE: an open breaker is a timed refusal by the site, and the
    agent must act on the remaining pause, not on a generic retryable transport
    failure. The shared taxonomy answer is rate_limited with retry_after_s set to
    the remaining cooldown; raising it as a ToolError here is the one mapping
    every CDP connector shares, because their broad "except Exception" fetch
    guards pass ToolError through untouched.
    """
    try:
        return await navigation_budget().acquire(host)
    except HostRefusingError as refusing:
        raise_tool_error(
            ConnectorError(
                ErrorCode.RATE_LIMITED,
                f"CDP navigation to {refusing.host} paused for {refusing.retry_after_s:g} s "
                f"after {refusing.refusals} refusals",
                provider=refusing.host,
                retry_after_s=refusing.retry_after_s,
            )
        )


@asynccontextmanager
# START_CONTRACT: open_owned_popup
# PURPOSE: Yield a raw-CDP popup opened from an owned page; attribute, budget, check and close only it.
# INPUTS: Owned _RawCdpPage opener, item URL (shape validated by the caller), explicit allowed hosts.
# OUTPUTS: Async context yielding the popup page; NavBlocked on a refused main document; NavigationPolicyError off-host; rate_limited ToolError on an open host breaker.
# SIDE_EFFECTS: Acquire/release one navigation permit; open one popup; close only targets whose openerId is the opener.
# END_CONTRACT: open_owned_popup
async def open_owned_popup(opener: PageLike, url: str, *, allowed_hosts: Collection[str]) -> AsyncIterator[_RawCdpPage]:
    """Open ``url`` from an owned raw-CDP page and yield the popup it created.

    The raw-CDP counterpart of Playwright's ``popup`` event for sources that
    must open an item from a loaded page (AliExpress challenges direct item
    navigation). Connectors import this name; the work happens in
    ``_raw_owned_popup``, the module-level hook point the live budget wraps
    (as ``open_page`` delegates to ``_raw_cdp_page``).
    """
    async with _raw_owned_popup(opener, url, allowed_hosts=allowed_hosts) as popup:
        yield popup


@lifecycle.browser_context
@asynccontextmanager
async def _raw_owned_popup(opener: PageLike, url: str, *, allowed_hosts: Collection[str]) -> AsyncIterator[_RawCdpPage]:
    """Open, attribute, budget, check and finally close one raw-CDP popup.

    Ownership is the popup's ``openerId`` equal to the opener's own target ID,
    never a URL or arrival time: another tab with the very same URL, including
    the operator's, is never a candidate and never closed.

    * The URL is host-checked before the open. The open takes a
      ``navigation_budget`` permit for the URL's host, as ``open_page`` does,
      and gives it back once the document is up (before the yield) or on error.
    * The latest main-frame Document response through the final URL check
      takes precedence over navigation timing. A refusal raises ``NavBlocked``
      and is reported to the breaker before the caller can extract content.
    * Host checks cover loading, the last redirect before yield and exit.
    * Cleanup always looks for owned targets at least once, then closes them;
      discovery and closing share one deadline. It also covers a popup that
      arrives after a failed or cancelled open.
    The caller validates the item URL's shape before calling.
    """
    if not isinstance(opener, _RawCdpPage) or not opener._target_id:
        raise TypeError("open_owned_popup needs an owned raw-CDP page")
    _check_final_host(url, allowed_hosts)
    if _websockets is None:
        raise RuntimeError("the raw-CDP popup needs the 'websockets' package (cdp extra)")
    browser_ws = _browser_ws_url()
    if not browser_ws:
        raise RuntimeError(f"CDP endpoint on {CDP_HOST}:{CDP_PORT} returned no websocket URL")
    permit = await _acquire_navigation_permit(urlsplit(url).hostname or "")
    owned: set[str] = set()
    try:
        async with _websockets.connect(
            browser_ws, max_size=_RAW_MAX_FRAME_BYTES, open_timeout=_RAW_CONNECT_TIMEOUT_S
        ) as bws:
            browser = _RawCdpPage(bws, "")

            async def discover(timeout: float) -> None:
                info = await browser._send("Target.getTargets", timeout=timeout)
                for target in info.get("targetInfos", []):
                    if isinstance(target, dict) and target.get("openerId") == opener._target_id:
                        target_id = target.get("targetId")
                        if isinstance(target_id, str) and _RAW_TARGET_ID_RE.fullmatch(target_id):
                            owned.add(target_id)

            async def cleanup() -> None:
                # One deadline for finding and closing: a slow Target.getTargets
                # may use what it needs, and whatever is left goes to closing.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _POPUP_CLEANUP_TIMEOUT_S
                grace_until = loop.time() + _POPUP_ARRIVAL_GRACE_S
                # Always look at least once: another popup may have arrived
                # after the first was found. Keep looking for a short while
                # when none has arrived yet (failed or cancelled open).
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        await discover(max(0.1, remaining - _POPUP_CLOSE_TARGET_TIMEOUT_S))
                    except Exception:
                        pass
                    if owned or loop.time() >= grace_until:
                        break
                    await asyncio.sleep(0.1)
                for target_id in sorted(owned):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        timeout_s = min(_POPUP_CLOSE_TARGET_TIMEOUT_S, remaining)
                        await asyncio.wait_for(
                            close_target(browser._send, target_id, timeout_s=timeout_s), timeout=remaining
                        )
                    except Exception:
                        pass

            try:
                opened = await opener._send(
                    "Runtime.evaluate",
                    {
                        "expression": _evaluate_expression("(url) => window.open(url, '_blank') !== null", url),
                        "returnByValue": True,
                        "awaitPromise": True,
                        "userGesture": True,
                    },
                    timeout=5.0,
                )
                if opened.get("exceptionDetails") or (opened.get("result") or {}).get("value") is not True:
                    raise RuntimeError("the browser refused to open the popup")
                async with asyncio.timeout(_POPUP_OPEN_TIMEOUT_S):
                    while not owned:
                        await discover(_POPUP_DISCOVER_TIMEOUT_S)
                        if not owned:
                            await asyncio.sleep(0.1)
                target_id = sorted(owned)[0]
                page_ws = urlunsplit(
                    urlsplit(browser_ws)._replace(path=f"/devtools/page/{target_id}", query="", fragment="")
                )
                async with _websockets.connect(
                    page_ws, max_size=_RAW_MAX_FRAME_BYTES, open_timeout=_RAW_CONNECT_TIMEOUT_S
                ) as pws:
                    page = _RawCdpPage(pws, target_id)
                    await page._send("Page.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                    tree = await page._send("Page.getFrameTree", timeout=_RAW_CONNECT_TIMEOUT_S)
                    main_frame = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
                    page._main_frame_id = main_frame if isinstance(main_frame, str) and main_frame else None
                    await page._send("Network.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                    await page._send("Runtime.enable", timeout=_RAW_CONNECT_TIMEOUT_S)
                    async with asyncio.timeout(_POPUP_LOAD_TIMEOUT_S):
                        while True:
                            try:
                                current = await current_page_url(page)
                            except RuntimeError as exc:
                                if str(exc) != "CDP returned no current main frame URL":
                                    raise
                                await asyncio.sleep(0.1)
                                continue
                            if current != "about:blank":
                                _check_final_host(current, allowed_hosts)
                                if await page.evaluate("() => document.readyState") == "complete":
                                    break
                            await asyncio.sleep(0.1)
                        # The response may predate Network.enable on a new popup.
                        timing = await page.evaluate(_NAVIGATION_STATUS_JS) if page._document_status is None else None
                        # The final frame-tree read can deliver both a redirect and a newer document status.
                        final = await current_page_url(page)
                        _check_final_host(final, allowed_hosts)
                        status = page._document_status
                        if status is None and isinstance(timing, int) and not isinstance(timing, bool) and timing > 0:
                            status = timing
                    if status in _NAV_FAIL_STATUSES:
                        raise NavBlocked(status, final)
                    permit.ok()
                    permit.release()
                    yield page
                    _check_final_host(await current_page_url(page), allowed_hosts)
            except NavBlocked as exc:
                # Settle before cleanup so a cancellation during teardown cannot
                # erase an already-observed refusal.
                permit.refused(exc.status)
                raise
            except NavigationPolicyError:
                permit.neutral()
                raise
            finally:
                # Shield the bounded cleanup but keep the caller's cancellation.
                # cleanup() bounds itself; the outer cap is only a backstop.
                cleanup_task = asyncio.create_task(asyncio.wait_for(cleanup(), timeout=_POPUP_CLEANUP_TIMEOUT_S + 1.0))
                cancelled = False
                while True:
                    try:
                        await asyncio.shield(cleanup_task)
                        break
                    except asyncio.CancelledError:
                        if cleanup_task.cancelled():
                            raise
                        cancelled = True
                    except Exception:
                        break
                if cancelled:
                    raise asyncio.CancelledError
    finally:
        # Idempotent: on the success path it was already released before the yield.
        permit.release()


async def _new_tab(ctx: BrowserContext) -> Page:
    """Open a tab in ``ctx`` — in the background over CDP when stealth is on."""
    browser = ctx.browser
    if not STEALTH or browser is None:
        return await ctx.new_page()
    try:
        cdp = await browser.new_browser_cdp_session()
    except Exception:
        return await ctx.new_page()
    target_id: str | None = None
    claimed_page: Page | None = None

    async def close_owned_target() -> None:
        try:
            # The browser CDP session may already be disposed during detach.
            close = (
                claimed_page.close()
                if claimed_page is not None
                else cdp.send("Target.closeTarget", {"targetId": target_id})
            )
            await asyncio.wait_for(close, timeout=_RAW_CONNECT_TIMEOUT_S)
        except Exception:
            pass

    try:
        async with asyncio.timeout(_TAB_OP_TIMEOUT_S):
            created = await cdp.send("Target.createTarget", _create_target_params())
            created_id = created.get("targetId")
            if not isinstance(created_id, str) or not created_id:
                raise RuntimeError("CDP Target.createTarget returned no targetId")
            target_id = created_id
            while True:
                # BrowserContext emits pages to every connected Playwright
                # client. Correlate against the CDP target id returned above
                # instead of accepting the first broadcast event.
                for page in tuple(ctx.pages):
                    try:
                        page_cdp = await ctx.new_cdp_session(page)
                        try:
                            info = await page_cdp.send("Target.getTargetInfo")
                        finally:
                            try:
                                await asyncio.wait_for(page_cdp.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
                            except Exception:
                                pass
                    except Exception:
                        continue
                    if info.get("targetInfo", {}).get("targetId") == target_id:
                        claimed_page = page
                        return page
                await asyncio.sleep(0.01)
    finally:
        if target_id is not None and claimed_page is None:
            await close_owned_target()
        try:
            await asyncio.wait_for(cdp.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
        except asyncio.CancelledError:
            # A claimed page is not handed back until this detach completes.
            if claimed_page is not None:
                await asyncio.shield(close_owned_target())
            raise
        except Exception:
            pass


async def _playwright_target_id(ctx: BrowserContext, page: Page) -> str:
    if getattr(ctx, "browser", None) is None or not hasattr(ctx, "new_cdp_session"):
        return ""
    try:
        page_cdp = await asyncio.wait_for(ctx.new_cdp_session(page), timeout=_RAW_CONNECT_TIMEOUT_S)
        try:
            info = await asyncio.wait_for(page_cdp.send("Target.getTargetInfo"), timeout=_RAW_CONNECT_TIMEOUT_S)
        finally:
            try:
                await asyncio.wait_for(page_cdp.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
            except Exception:
                pass
    except Exception:
        return ""
    target_id = (info.get("targetInfo") or {}).get("targetId") if isinstance(info, dict) else None
    return target_id if isinstance(target_id, str) else ""


async def _goto_playwright(
    page: Page,
    url: str,
    *,
    wait_until: Literal["commit", "domcontentloaded"],
    timeout_ms: float,
    wait_for_dom_parsed: bool,
) -> Any:
    if not (wait_for_dom_parsed and hasattr(page, "on") and hasattr(page, "remove_listener")):
        return await page.goto(url, wait_until=wait_until, timeout=timeout_ms)
    early_fail: asyncio.Future[tuple[int, str]] = asyncio.get_running_loop().create_future()
    fail_statuses = _NAV_FAIL_STATUSES - _ANTIBOT_RECHECK_STATUSES

    def _on_response(resp: Any) -> None:
        if early_fail.done():
            return
        try:
            if resp.frame == page.main_frame and resp.request.is_navigation_request() and resp.status in fail_statuses:
                early_fail.set_result((resp.status, getattr(resp, "url", "") or ""))
        except Exception:
            pass

    page.on("response", _on_response)
    goto_task: asyncio.Task[Any] = asyncio.create_task(page.goto(url, wait_until=wait_until, timeout=timeout_ms))
    wait_set: list[asyncio.Future[Any]] = [goto_task, early_fail]
    try:
        done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
        if early_fail in done:
            fail_status, fail_url = early_fail.result()
            if not fail_url:
                try:
                    fail_url = page.url
                except Exception:
                    fail_url = ""
            raise NavBlocked(fail_status, fail_url)
        return await goto_task
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass
        if not goto_task.done():
            goto_task.cancel()
        try:
            await goto_task
        except (asyncio.CancelledError, Exception):
            pass


async def _close_playwright_tab(ctx: BrowserContext, page: Page, owned_target_id: str, compat_session: Any) -> None:
    async def cleanup() -> None:
        try:
            await asyncio.wait_for(page.close(), timeout=2.0 if owned_target_id else _TAB_OP_TIMEOUT_S)
        except Exception:
            pass
        browser = getattr(ctx, "browser", None)
        if owned_target_id and browser is not None and hasattr(browser, "new_browser_cdp_session"):
            browser_cdp: Any = None
            try:
                browser_cdp = await asyncio.wait_for(browser.new_browser_cdp_session(), timeout=_RAW_CONNECT_TIMEOUT_S)

                async def _cdp_send(
                    method: str, params: dict[str, Any] | None = None, *, timeout: float = _RAW_CONNECT_TIMEOUT_S
                ) -> Any:
                    return await asyncio.wait_for(browser_cdp.send(method, params or {}), timeout=timeout)

                await asyncio.wait_for(
                    close_target(_cdp_send, owned_target_id, timeout_s=_RAW_CONNECT_TIMEOUT_S),
                    timeout=_TAB_OP_TIMEOUT_S,
                )
            except Exception:
                pass
            finally:
                if browser_cdp is not None:
                    try:
                        await asyncio.wait_for(browser_cdp.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
                    except Exception:
                        pass
        if compat_session is not None:
            try:
                await asyncio.wait_for(compat_session.detach(), timeout=_RAW_CONNECT_TIMEOUT_S)
            except Exception:
                pass
        if STEALTH and sys.platform in ("win32", "darwin"):
            await asyncio.to_thread(_hide_chrome_windows)

    cleanup_task = asyncio.create_task(asyncio.wait_for(cleanup(), timeout=_TAB_OP_TIMEOUT_S + 2.0))
    cancelled = False
    while True:
        try:
            await asyncio.shield(cleanup_task)
            break
        except asyncio.CancelledError:
            if cleanup_task.cancelled():
                raise
            cancelled = True
        except Exception:
            break
    if cancelled:
        raise asyncio.CancelledError


@asynccontextmanager
async def _playwright_page(
    url: str,
    wait_ms: int = 5000,
    *,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
    allowed_hosts: Collection[str] | None = None,
) -> AsyncIterator[Page]:
    if ozon_windows_compat:
        _validate_ozon_compat_url(url)
    timeout_ms = _navigation_timeout_ms(navigation_timeout_ms)
    async with get_context() as ctx:
        page = await asyncio.wait_for(_new_tab(ctx), timeout=_TAB_OP_TIMEOUT_S)
        compat_session = None
        owned_target_id = ""
        try:
            owned_target_id = await _playwright_target_id(ctx, page)
            if ozon_windows_compat:
                compat_session = await asyncio.wait_for(ctx.new_cdp_session(page), timeout=_RAW_CONNECT_TIMEOUT_S)
                version = await asyncio.wait_for(
                    compat_session.send("Browser.getVersion"), timeout=_RAW_CONNECT_TIMEOUT_S
                )
                await asyncio.wait_for(
                    compat_session.send("Network.setUserAgentOverride", _windows_chrome_ua_override(version)),
                    timeout=_RAW_CONNECT_TIMEOUT_S,
                )
            wait_until: Literal["commit", "domcontentloaded"] = "commit" if wait_for_dom_parsed else "domcontentloaded"
            deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
            async with nav_guard.playwright_guard(ctx, page, allowed_hosts=allowed_hosts):
                with span("browser.navigate"):
                    resp = await _goto_playwright(
                        page, url, wait_until=wait_until, timeout_ms=timeout_ms, wait_for_dom_parsed=wait_for_dom_parsed
                    )
                status = resp.status if resp is not None else None
                if status in _ANTIBOT_RECHECK_STATUSES:
                    deadline = max(deadline, asyncio.get_running_loop().time() + _ANTIBOT_RECHECK_S)
                    try:
                        async with page.expect_navigation(
                            wait_until=wait_until, timeout=_ANTIBOT_RECHECK_S * 1000
                        ) as navigation:
                            pass
                        reloaded = await navigation.value
                        if reloaded is not None:
                            status = reloaded.status
                    except _PlaywrightTimeoutError:
                        pass
            if status in _NAV_FAIL_STATUSES:
                final = ""
                try:
                    final = page.url
                except Exception:
                    pass
                raise NavBlocked(status, final)
            if wait_for_dom_parsed:
                remaining = min(timeout_ms / 1000, deadline - asyncio.get_running_loop().time())
                try:
                    async with asyncio.timeout(max(0, remaining)):
                        await page.wait_for_function(_DOM_PARSED_JS, timeout=max(1, remaining * 1000))
                except (TimeoutError, _PlaywrightTimeoutError) as exc:
                    raise TimeoutError(_UNPARSED_MSG) from exc
            if wait_ms > 0:
                await page.wait_for_timeout(wait_ms)
            if STEALTH and sys.platform in ("win32", "darwin"):
                await asyncio.to_thread(_hide_chrome_windows)
            yield page
        finally:
            await _close_playwright_tab(ctx, page, owned_target_id, compat_session)


def _check_final_host(url: str, allowed_hosts: Collection[str]) -> None:
    """Reject a navigation that escaped the caller's host policy."""
    from mcp_core.url_policy import url_on_hosts

    if not url_on_hosts(url, allowed_hosts):
        raise NavigationPolicyError(url, allowed_hosts)


class NavigationPolicyError(RuntimeError):
    """The final navigation host was outside the caller's explicit policy."""

    def __init__(self, final_url: str, allowed_hosts: Collection[str]) -> None:
        self.final_url = final_url
        self.allowed_hosts = frozenset(allowed_hosts)
        super().__init__("CDP navigation left the allowed host policy")


@asynccontextmanager
# START_CONTRACT: open_page
# PURPOSE: Yield one compatible provider’s page with the existing guarded CDP default and bounded cleanup.
# INPUTS: HTTP(S) URL, settle delay, host policy, positive finite navigation timeout and opt-in wait_for_dom_parsed.
# TIMEOUT: Source override wins over CHROME_NAV_TIMEOUT_MS; absent global default is 20000ms.
# RECHECK: Main-document 401/403 get one bounded main-frame reload wait (R-CDP-NAV-TIMEOUT.antibot-recheck).
# OUTPUTS: Async context yielding PageLike; raises scheme, host-policy or navigation failures; an open host breaker raises ToolError rate_limited with retry_after_s.
# SIDE_EFFECTS: Acquire/release navigation permits; attach/autostart Chrome and create/close one tab.
# END_CONTRACT: open_page
async def open_page(
    url: str,
    wait_ms: int = 5000,
    *,
    allowed_hosts: Collection[str] | None,
    navigation_timeout_ms: float | None = None,
    ozon_windows_compat: bool = False,
    wait_for_dom_parsed: bool = False,
) -> AsyncIterator[PageLike]:
    """Open one owned tab via the selected provider (by default, the operator’s CDP Chrome).

    Enforces http(s) scheme + explicit ``allowed_hosts`` (before open and after
    redirects), acquires a host/global ``navigation_budget`` permit for the
    navigation phase (releasing before yield). CDP retains its 401/403 recheck
    and raw fallback on attach timeout. A refusal never switches providers.
    """
    low = (url or "").strip().lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        raise ValueError("open_page refuses a non-http(s) URL (scheme guard)")
    if ozon_windows_compat:
        _validate_ozon_compat_url(url)
    # Never infer authorization from an agent-controlled input URL; an empty
    # policy denies everything before permits, browser attach or navigation.
    host_policy = frozenset(allowed_hosts or ())
    _check_final_host(url, host_policy)
    initial_host = urlsplit(url).hostname

    timeout_ms = _navigation_timeout_ms(navigation_timeout_ms)
    from mcp_core.transport.providers import prepare_provider_page

    prepared = prepare_provider_page(
        url,
        wait_ms,
        allowed_hosts=host_policy,
        navigation_timeout_ms=timeout_ms,
        ozon_windows_compat=ozon_windows_compat,
        wait_for_dom_parsed=wait_for_dom_parsed,
    )
    # The managed provider retains the same lease from before queuing until tab cleanup.
    # An independent browser must neither reserve nor inspect that dedicated profile.
    with prepared.lease():
        # An open host breaker is rate_limited with retry_after_s (R-CDP-HOST-PAUSE).
        permit = await _acquire_navigation_permit(initial_host or "")
        stack = AsyncExitStack()
        try:
            page = await prepared.enter(stack)
            _check_final_host(page.url, host_policy)
            if ozon_windows_compat:
                try:
                    _validate_ozon_compat_url(page.url)
                except ValueError as exc:
                    raise NavigationPolicyError(page.url, _OZON_COMPAT_HOSTS) from exc
            permit.ok()
        except NavBlocked as exc:
            # The host actively refused the main document: that is the signal the
            # breaker counts.
            permit.refused(exc.status)
            await stack.aclose()
            raise
        except NavigationPolicyError:
            # We refused the navigation, not the host: neither blame it (refused) nor
            # credit it (ok — which would wipe its refusal record and close an open
            # breaker on an event we caused).
            permit.neutral()
            await stack.aclose()
            raise
        except BaseException:
            await stack.aclose()
            raise
        finally:
            permit.release()
        try:
            with span("browser.session"):
                yield page
        finally:
            await stack.aclose()


# END_BLOCK_OWNED_NAVIGATION
