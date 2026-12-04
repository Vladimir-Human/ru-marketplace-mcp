"""The Chrome launchers must not demand closing the everyday Chrome.

Chrome allows a second instance with its own ``--user-data-dir``, so the
launchers refuse only the case that actually breaks: another Chrome holding
*this* profile. The checks are static — the scripts are read, never run,
because running them starts a real browser.
"""

from __future__ import annotations

import http.server
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PS1 = REPO_ROOT / "scripts" / "start_chrome_cdp.ps1"
SH = REPO_ROOT / "scripts" / "start_chrome_cdp.sh"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_powershell_launcher_no_longer_refuses_any_running_chrome():
    text = _read(PS1)

    # Any running Chrome counts only for -AllowMainProfile: Chrome's own User
    # Data is held by an everyday Chrome that does not name it on its command line.
    any_chrome = [line for line in text.splitlines() if "Get-Process chrome" in line]
    assert any_chrome
    assert all("$AllowMainProfile -and" in line for line in any_chrome)
    assert "Close all Chrome windows" not in text
    assert "CDP requires Chrome to start fresh" not in text


def test_the_powershell_launcher_checks_the_cdp_endpoint_first():
    text = _read(PS1)

    assert "/json/version" in text
    assert "already running on port" in text
    # The operator is told how to see the window that is already up.
    assert "marketplace-mcp browser show" in text


def test_the_powershell_launcher_refuses_only_the_same_profile():
    text = _read(PS1)

    assert "Get-CimInstance Win32_Process" in text
    # Anchored separately for quoted and bare paths so "Shop Two" never matches "Shop".
    assert (
        "$profilePattern = '(?:--user-data-dir=\"' + $escapedProfile + '\\\\?\"(?:\\s|$)|--user-data-dir=' + $escapedProfile + '\\\\?(?:\\s|$))'"
        in text
    )
    assert "-match $profilePattern" in text
    assert "IndexOf($Profile" not in text
    assert "Another Chrome is already using the profile" in text
    assert "exit 2" in text


def test_the_powershell_launcher_points_at_the_browser_show_verb_when_hidden():
    text = _read(PS1)

    assert "The window is off-screen" in text
    assert "marketplace-mcp browser show" in text


def test_the_powershell_launcher_stays_readable_by_windows_powershell_5_1():
    """v2.5.2: em-dashes in the BOM-less script broke the 5.1 parser.

    The file must stay ASCII without a BOM, or Windows PowerShell 5.1 reads a
    long dash as a quote and the script stops parsing. Line endings are not
    checked: 5.1 reads LF and CRLF alike, and a Windows checkout with
    core.autocrlf turns LF into CRLF on disk.
    """
    raw = PS1.read_bytes()

    assert not raw.startswith(b"\xef\xbb\xbf"), "a BOM would change how 5.1 reads the first line"
    assert all(byte < 128 for byte in raw), "the launcher must stay ASCII for Windows PowerShell 5.1"


def test_the_shell_launcher_applies_the_same_three_steps():
    text = _read(SH)
    # 1. The CDP endpoint already answers.
    assert "/json/version" in text
    assert "already running on port" in text
    # 2. The same profile is locked by another Chrome.
    assert 'pgrep -f -- "--user-data-dir=${PROFILE}( |\\$)"' in text
    assert "another Chrome is already using the profile" in text
    assert "exit 2" in text
    # 3. Chrome starts even when other Chrome windows are open.
    assert "Close all Chrome windows" not in text


def test_the_manual_launchers_are_visible_by_default():
    """The owner decision: a human launch is on-screen; hidden is opt-in."""
    ps1 = _read(PS1)
    assert "[switch]$Hidden" in ps1
    # -Visible is still accepted, but it no longer drives the off-screen branch.
    assert "[switch]$Visible" in ps1
    assert "if (-not $Visible)" not in ps1
    assert ps1.count("if ($Hidden)") >= 2
    assert "--window-position=-32000,-32000" in ps1

    sh = _read(SH)
    assert "--hidden)" in sh
    assert "HIDDEN=1" in sh
    # macOS hides the app only when --hidden was asked for.
    assert '"$HIDDEN" == "1"' in sh
    assert "CHROME_STEALTH" not in sh.split("nohup")[-1]


def test_the_powershell_launcher_quotes_the_profile_path():
    """(audit S2-F1) Start-Process joins arguments with bare spaces: "User Data" split in two."""
    text = _read(PS1)

    assert '"--user-data-dir=`"$Profile`""' in text
    assert "$Profile.TrimEnd('\\')" in text


def test_the_powershell_launcher_fails_when_cdp_never_binds():
    """(audit S2-F5) Like the shell launcher: wait about 12 s, then exit 1."""
    text = _read(PS1)
    tail = text.split("Start-Process @startParams", 1)[1]

    assert "for ($i = 0; $i -lt 30; $i++)" in tail
    assert "exit 1" in tail.split('Write-Host "CDP ready')[0]
    assert "Wait a few seconds" not in text


def test_the_shell_launcher_asks_the_endpoint_before_saying_already_running():
    """(audit S2-F2) Any listener on the port is not Chrome: probe /json/version first."""
    text = _read(SH)
    probe = text.index('curl -sf -m 1 "http://127.0.0.1:$PORT/json/version"')
    already = text.index("already running on port")
    listener = text.index('ss -ltn "sport = :$PORT"')

    assert probe < already < listener
    assert "does not answer as a CDP endpoint" in text


@pytest.mark.req("R-CHROME-LAUNCHER")
def test_the_powershell_launcher_discovers_env_localappdata_and_edge_binaries():
    text = _read(PS1)

    override_idx = text.index("$env:CHROME_BINARY")
    progfiles_idx = text.index("${env:ProgramFiles}\\Google\\Chrome\\Application\\chrome.exe")
    localapp_idx = text.index("${env:LOCALAPPDATA}\\Google\\Chrome\\Application\\chrome.exe")
    edge_idx = text.index("Microsoft\\Edge\\Application\\msedge.exe")
    assert override_idx < progfiles_idx < localapp_idx < edge_idx
    assert "Name='chrome.exe' OR Name='msedge.exe'" in text


@pytest.mark.req("R-CHROME-LAUNCHER")
def test_powershell_launcher_verifies_cdp_json_bounds_quoted_profiles_and_trims_drive_root() -> None:
    text = _read(PS1)

    assert "ConvertFrom-Json" in text
    assert ".Browser" in text and ".webSocketDebuggerUrl" in text
    assert "$Profile.Length -gt 3" not in text
    assert "$Profile = $Profile.TrimEnd('\\')" in text

    escaped = re.escape(r"C:\Profiles\Shop")
    pattern = re.compile(rf'(?:--user-data-dir="{escaped}\\?"(?:\s|$)|--user-data-dir={escaped}\\?(?:\s|$))', re.I)
    assert pattern.search(r'chrome.exe --user-data-dir="C:\Profiles\Shop" about:blank') is not None
    assert pattern.search(r'chrome.exe --user-data-dir="C:\Profiles\Shop\" about:blank') is not None
    assert pattern.search(r"chrome.exe --user-data-dir=C:\Profiles\Shop about:blank") is not None
    assert pattern.search(r'chrome.exe --user-data-dir="C:\Profiles\Shop Two" about:blank') is None
    assert pattern.search(r'chrome.exe --user-data-dir="C:\Profiles\Shop-2" about:blank') is None

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        fn_match = re.search(r"(function Get-CdpVersion \{.*?\n\})", text, re.S)
        assert fn_match is not None
        fn_body = fn_match.group(1)

        state = {"body": b"<html>not chrome</html>", "ctype": "text/html"}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", str(state["ctype"]))
                self.end_headers()
                self.wfile.write(bytes(state["body"]))

            def log_message(self, fmt: str, *args: object) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            ps_check = f"$Port = {port}\n{fn_body}\nif (Get-CdpVersion) {{ 'READY' }} else {{ 'NOT_READY' }}"
            html_out = subprocess.run(
                [shell, "-NoProfile", "-Command", ps_check], capture_output=True, text=True, check=True
            )
            assert html_out.stdout.strip() == "NOT_READY"

            state["ctype"] = "application/json"
            state["body"] = json.dumps({"status": "ok"}).encode("utf-8")
            other_out = subprocess.run(
                [shell, "-NoProfile", "-Command", ps_check], capture_output=True, text=True, check=True
            )
            assert other_out.stdout.strip() == "NOT_READY"

            state["body"] = json.dumps(
                {"Browser": "Chrome/136.0.0.0", "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/1"}
            ).encode("utf-8")
            cdp_out = subprocess.run(
                [shell, "-NoProfile", "-Command", ps_check], capture_output=True, text=True, check=True
            )
            assert cdp_out.stdout.strip() == "READY"
        finally:
            srv.shutdown()
            srv.server_close()


@pytest.mark.req("R-CDP-PORT-FALLBACK.launchers")
def test_launchers_support_automatic_fallback_and_port_file_persistence(tmp_path) -> None:
    ps1 = _read(PS1)
    assert ".cdp-port.json" in ps1
    assert "CHROME_CDP_PORT_FALLBACK" in ps1
    assert "CHROME_CDP_PORT_RANGE" in ps1
    assert "PSBoundParameters.ContainsKey('Port')" in ps1
    assert "ExclusiveAddressUse" in ps1

    sh = _read(SH)
    assert ".cdp-port.json" in sh
    assert "CHROME_CDP_PORT_FALLBACK" in sh
    assert "CHROME_CDP_PORT_RANGE" in sh
    assert "PORT_EXPLICIT" in sh

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        # Verify start_chrome_cdp.ps1 parses cleanly with zero syntax errors.
        parse_cmd = (
            "$errs = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{PS1}', [ref]$null, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { $_.Message }; exit 1 }"
        )
        subprocess.run([shell, "-NoProfile", "-Command", parse_cmd], capture_output=True, text=True, check=True)

        # Exercise Test-LoopbackPortFree, Get-FreeFallbackPort, Write/Read-PersistedCdpPort on a real busy socket.
        fn_blocks = []
        for fn_name in (
            "Test-LoopbackPortFree",
            "Get-FallbackCandidatePorts",
            "Get-FreeFallbackPort",
            "Read-PersistedCdpPort",
            "Write-PersistedCdpPort",
        ):
            match = re.search(rf"(function {re.escape(fn_name)} \{{.*?\n\}})", ps1, re.S)
            assert match is not None, fn_name
            fn_blocks.append(match.group(1))
        helpers = "\n".join(fn_blocks)

        class BusyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt: str, *args: object) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), BusyHandler)
        busy_port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            profile_dir = tmp_path / "ps-profile"
            profile_dir.mkdir()
            ps_script = (
                f"{helpers}\n"
                f"$env:CHROME_CDP_PORT_RANGE = '{busy_port}'\n"
                f"$busyFree = Test-LoopbackPortFree -CheckPort {busy_port}\n"
                f"$picked = Get-FreeFallbackPort -ExcludePort {busy_port}\n"
                f"Write-PersistedCdpPort -ProfileDir '{profile_dir}' -ActivePort $picked\n"
                f"$roundTrip = Read-PersistedCdpPort -ProfileDir '{profile_dir}'\n"
                'Write-Output "$busyFree|$picked|$roundTrip"\n'
            )
            out = subprocess.run(
                [shell, "-NoProfile", "-Command", ps_script], capture_output=True, text=True, check=True
            )
            busy_free, picked_str, round_trip_str = out.stdout.strip().splitlines()[-1].split("|")
            assert busy_free == "False"
            assert int(picked_str) != busy_port and 1 <= int(picked_str) <= 65535
            assert int(round_trip_str) == int(picked_str)
        finally:
            srv.shutdown()
            srv.server_close()

    bash = shutil.which("bash")
    if bash:
        # Pass bytes via stdin so Windows WSL / Git Bash never trips on drive-letter path translation.
        subprocess.run([bash, "-n"], input=SH.read_bytes(), capture_output=True, check=True)
