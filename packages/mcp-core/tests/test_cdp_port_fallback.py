"""Exercise automatic CDP port fallback over real loopback HTTP, without Chrome.

Real ``HTTPServer`` instances occupy or answer on loopback ports so the probe,
bind-availability check, and persisted-port reuse all cross the real socket and
HTTP boundary. Only Chrome spawning (``_start_chrome_with_cdp``), Playwright
attachment (``_attach_browser``), and browser-level websocket commands
(``_websockets``) are faked so no real browser is launched.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp_core.errors import TransportDownError
from mcp_core.transport import chrome_cdp


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _loopback_server(*, status: int = 404, version: bool = False, port: int = 0):
    """Run a real loopback HTTP server answering /json/version and /json/list."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/json/version":
                if version:
                    payload = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{bound_port}/devtools/browser/test",
                        }
                    ).encode("utf-8")
                    self._reply(200, payload)
                else:
                    self._reply(status, b"")
            elif self.path in ("/json/list", "/json") and version:
                payload = json.dumps(
                    [
                        {"id": "page-1", "type": "page", "title": "anchor"},
                        {"id": "worker-1", "type": "service_worker"},
                    ]
                ).encode("utf-8")
                self._reply(200, payload)
            else:
                self._reply(404, b"")

        def _reply(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    bound_port = int(server.server_address[1])
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    try:
        yield bound_port
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2.0)


def _bind_chrome_cdp(monkeypatch, *, host: str, port: int, profile: Path, loopback: bool = True) -> None:
    monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
    monkeypatch.setattr(chrome_cdp, "CDP_PORT", port)
    monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{port}")
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", loopback)
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
    monkeypatch.setattr(chrome_cdp, "STEALTH", False)
    monkeypatch.setattr(chrome_cdp, "_AUTOSTART_LOCK", asyncio.Lock())
    monkeypatch.setattr(chrome_cdp, "_autostart_failure", None)
    monkeypatch.setattr(chrome_cdp, "_last_spawn", None)
    if hasattr(chrome_cdp, "_active_fallback_port"):
        monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)


class _FakeBrowserWs:
    """Minimal websocket recording browser-level commands without launching Chrome."""

    def __init__(self) -> None:
        self.url = ""
        self.sent: list[tuple[str, dict]] = []
        self._pending: list[tuple[int, str]] = []

    async def send(self, message: str) -> None:
        payload = json.loads(message)
        self.sent.append((payload["method"], payload.get("params", {})))
        self._pending.append((payload["id"], payload["method"]))

    async def recv(self) -> str:
        msg_id, method = self._pending.pop(0)
        results = {
            "Browser.getWindowForTarget": {
                "windowId": 9,
                "bounds": {"left": 80, "top": 40, "width": 1280, "height": 720, "windowState": "normal"},
            },
            "Target.createTarget": {"targetId": "opened-1"},
        }
        return json.dumps({"id": msg_id, "result": results.get(method, {})})


def _install_fake_ws(monkeypatch) -> _FakeBrowserWs:
    sock = _FakeBrowserWs()

    @asynccontextmanager
    async def connect(url: str, **_kwargs: object):
        sock.url = url
        yield sock

    monkeypatch.setattr(chrome_cdp, "_websockets", SimpleNamespace(connect=connect))
    return sock


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
async def test_start_browser_falls_back_to_free_port_and_persists(monkeypatch, tmp_path):
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary, _loopback_server(status=404) as busy_candidate:
        free_candidate = _free_loopback_port()
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", f"{busy_candidate},{free_candidate}")

        spawned_servers: list[tuple[HTTPServer, Thread]] = []
        spawned_ports: list[int] = []

        def fake_spawn(*, stealth: bool = False):
            port = chrome_cdp.CDP_PORT
            spawned_ports.append(port)

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/fallback",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        try:
            report = await chrome_cdp.start_browser(visible=True)
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert report["ok"] is True, report
        assert report["started"] is True and report["already_running"] is False
        assert report["port"] == free_candidate
        assert spawned_ports == [free_candidate]
        assert free_candidate == chrome_cdp.CDP_PORT
        assert f"http://127.0.0.1:{free_candidate}" == chrome_cdp.CDP_URL

        persisted = json.loads((profile / ".cdp-port.json").read_text(encoding="utf-8"))
        assert persisted["port"] == free_candidate
        assert persisted["host"] == "127.0.0.1"
        assert isinstance(persisted["updated_at"], (int, float))


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
async def test_fallback_skips_unrelated_ready_devtools_browser_in_range(monkeypatch, tmp_path):
    """SECURITY.md: never hijack an unrelated DevTools browser on another port."""
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary, _loopback_server(version=True) as unrelated_browser:
        free_candidate = _free_loopback_port()
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", f"{unrelated_browser},{free_candidate}")

        spawned_servers: list[tuple[HTTPServer, Thread]] = []
        spawned_ports: list[int] = []

        def fake_spawn(*, stealth: bool = False):
            port = chrome_cdp.CDP_PORT
            spawned_ports.append(port)

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/own",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        try:
            report = await chrome_cdp.start_browser(visible=True)
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert report["ok"] is True and report["started"] is True, report
        assert report["port"] == free_candidate
        assert report["port"] != unrelated_browser
        assert spawned_ports == [free_candidate]


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
async def test_fallback_uses_ephemeral_port_when_range_is_exhausted(monkeypatch, tmp_path):
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with (
        _loopback_server(status=404) as held_primary,
        _loopback_server(status=404) as busy_1,
        _loopback_server(status=404) as busy_2,
    ):
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", f"{busy_1},{busy_2}")

        spawned_servers: list[tuple[HTTPServer, Thread]] = []

        def fake_spawn(*, stealth: bool = False):
            port = chrome_cdp.CDP_PORT

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/eph",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        try:
            report = await chrome_cdp.start_browser(visible=True)
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert report["ok"] is True and report["started"] is True, report
        assert report["port"] not in {held_primary, busy_1, busy_2}
        assert 1 <= report["port"] <= 65535
        persisted = json.loads((profile / ".cdp-port.json").read_text(encoding="utf-8"))
        assert persisted["port"] == report["port"]


@pytest.mark.req("R-CDP-PORT-FALLBACK.concurrent-autostart")
async def test_concurrent_autostart_falls_back_once_and_all_attach(monkeypatch, tmp_path):
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary:
        free_candidate = _free_loopback_port()
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", str(free_candidate))

        spawned_servers: list[tuple[HTTPServer, Thread]] = []
        spawn_count = 0
        attached_urls: list[str] = []

        def fake_spawn():
            nonlocal spawn_count
            spawn_count += 1
            port = chrome_cdp.CDP_PORT

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/concurrent",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        @asynccontextmanager
        async def fake_attach():
            attached_urls.append(chrome_cdp.CDP_URL)
            yield f"browser@{chrome_cdp.CDP_PORT}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        monkeypatch.setattr(chrome_cdp, "_attach_browser", fake_attach)

        async def use_browser() -> str:
            async with chrome_cdp.get_browser() as browser:
                return str(browser)

        try:
            results = await asyncio.gather(*(use_browser() for _ in range(5)))
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert spawn_count == 1
        assert results == [f"browser@{free_candidate}"] * 5
        assert attached_urls == [f"http://127.0.0.1:{free_candidate}"] * 5
        persisted = json.loads((profile / ".cdp-port.json").read_text(encoding="utf-8"))
        assert persisted["port"] == free_candidate


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
async def test_persisted_port_is_reused_across_all_entry_points_without_spawning(monkeypatch, tmp_path):
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary, _loopback_server(version=True) as saved_port:
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": saved_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        spawn = Mock(return_value=(False, "unexpected spawn"))
        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

        # 1. cdp_endpoint_status (marketplace_health)
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        ep = chrome_cdp.cdp_endpoint_status()
        assert ep["reachable"] is True and ep["port"] == saved_port and ep["page_targets"] == 1

        # 2. browser_status
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        ws = _install_fake_ws(monkeypatch)
        st = await chrome_cdp.browser_status()
        assert st["reachable"] is True and st["port"] == saved_port and st["window"] == "visible"
        assert f":{saved_port}/" in ws.url

        # 3. show_browser_window
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        ws = _install_fake_ws(monkeypatch)
        shown = await chrome_cdp.show_browser_window()
        assert shown["ok"] is True and shown["target_id"] == "page-1"
        assert f":{saved_port}/" in ws.url

        # 4. probe_session (doctor)
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)

        @asynccontextmanager
        async def fake_attach():
            yield SimpleNamespace(contexts=["ctx"])

        monkeypatch.setattr(chrome_cdp, "_attach_browser", fake_attach)
        pr = await chrome_cdp.probe_session()
        assert pr["reachable"] is True and pr["port"] == saved_port and pr["contexts"] == 1

        # 5. start_browser (reuses persisted endpoint, never spawns)
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        sb = await chrome_cdp.start_browser(visible=True)
        assert sb["ok"] is True and sb["already_running"] is True and sb["started"] is False
        assert sb["port"] == saved_port

        # 6. get_browser
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        async with chrome_cdp.get_browser():
            assert saved_port == chrome_cdp.CDP_PORT
            assert f"http://127.0.0.1:{saved_port}" == chrome_cdp.CDP_URL

        # 7. open_tabs (unblock)
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        ws = _install_fake_ws(monkeypatch)
        opened = await chrome_cdp.open_tabs(["https://example.com/"])
        assert opened["ok"] is True and opened["target_ids"] == ["opened-1"]
        assert f":{saved_port}/" in ws.url

        spawn.assert_not_called()


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
async def test_persisted_port_is_reused_when_primary_port_is_unreachable(monkeypatch, tmp_path):
    """If everyday Chrome later closed (9222 free), still reuse our running fallback Chrome."""
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    free_primary = _free_loopback_port()
    with _loopback_server(version=True) as saved_port:
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": saved_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=free_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        spawn = Mock(return_value=(False, "unexpected spawn"))
        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

        report = await chrome_cdp.start_browser(visible=True)
        assert report["ok"] is True and report["already_running"] is True and report["port"] == saved_port
        spawn.assert_not_called()


@pytest.mark.req("R-CDP-PORT-FALLBACK.explicit-strict")
@pytest.mark.parametrize(
    ("mode", "fallback_env", "is_loopback"),
    [
        ("explicit", "1", True),
        ("disabled", "0", True),
        ("remote", "1", False),
    ],
)
async def test_explicit_port_disabled_fallback_and_remote_keep_strict_refusal(
    monkeypatch, tmp_path, mode, fallback_env, is_loopback
):
    profile = tmp_path / "private-profile-secret"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary, _loopback_server(version=True) as saved_port:
        free_candidate = _free_loopback_port()
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": saved_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile, loopback=is_loopback)
        if mode == "explicit":
            monkeypatch.setenv("CHROME_CDP_PORT", str(held_primary))
        else:
            monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", fallback_env)
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", str(free_candidate))
        spawn = Mock(return_value=(False, "unexpected spawn"))
        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

        report = await chrome_cdp.start_browser(visible=True)
        assert report["ok"] is False and report["started"] is False
        assert str(held_primary) in str(report["reason"])
        assert "another program" in str(report["reason"]).lower()

        with pytest.raises(TransportDownError) as exc:
            async with chrome_cdp.get_browser():
                pytest.fail("strict held port must not yield a browser")
        assert str(held_primary) in str(exc.value)
        assert "private-profile-secret" not in str(exc.value)
        spawn.assert_not_called()


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
@pytest.mark.parametrize(
    "bad_content",
    [
        "{not json",
        json.dumps({"port": "9223"}),
        json.dumps({"port": True}),
        json.dumps({"port": 0}),
        json.dumps({"port": 70000}),
        json.dumps({"host": "evil.example", "port": 9223}),
        "x" * 5000,
    ],
)
async def test_malformed_or_non_loopback_port_files_are_ignored_safely(monkeypatch, tmp_path, bad_content):
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    (profile / ".cdp-port.json").write_text(bad_content, encoding="utf-8")
    with _loopback_server(status=404) as held_primary:
        free_candidate = _free_loopback_port()
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", str(free_candidate))

        spawned_servers: list[tuple[HTTPServer, Thread]] = []

        def fake_spawn(*, stealth: bool = False):
            port = chrome_cdp.CDP_PORT

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/clean",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        try:
            report = await chrome_cdp.start_browser(visible=True)
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert report["ok"] is True and report["port"] == free_candidate
        persisted = json.loads((profile / ".cdp-port.json").read_text(encoding="utf-8"))
        assert persisted["port"] == free_candidate


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
async def test_failed_fallback_launch_does_not_persist_dead_port_or_leak_profile(monkeypatch, tmp_path):
    profile = tmp_path / "secret-user-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary:
        free_candidate = _free_loopback_port()
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", str(free_candidate))
        monkeypatch.setattr(
            chrome_cdp,
            "_start_chrome_with_cdp",
            Mock(return_value=(False, f"unusable profile {profile}")),
        )

        with pytest.raises(RuntimeError) as exc:
            async with chrome_cdp.get_browser():
                pytest.fail("failed fallback launch must not yield a browser")

        assert "secret-user-profile" not in str(exc.value)
        assert not (profile / ".cdp-port.json").exists()


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
async def test_unset_env_port_falls_back_from_default_and_default_launch_clears_stale_file(monkeypatch, tmp_path):
    """Unset CHROME_CDP_PORT triggers fallback when default port is held, and clears stale file on default launch."""
    from mcp_core.transport import cdp_port

    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    monkeypatch.delenv("CHROME_CDP_PORT", raising=False)
    monkeypatch.delenv("CHROME_CDP_PORT_FALLBACK", raising=False)

    # Part 1: default port held -> automatic fallback with CHROME_CDP_PORT completely unset.
    with _loopback_server(status=404) as held_default:
        free_candidate = _free_loopback_port()
        monkeypatch.setattr(cdp_port, "DEFAULT_CDP_PORT", held_default)
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_default, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT_RANGE", str(free_candidate))

        spawned_servers: list[tuple[HTTPServer, Thread]] = []

        def fake_spawn(*, stealth: bool = False):
            port = chrome_cdp.CDP_PORT

            class ReadyHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "Browser": "Chrome/158.0.0.0",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/unset",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args: object) -> None:
                    pass

            srv = HTTPServer(("127.0.0.1", port), ReadyHandler)
            thread = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            spawned_servers.append((srv, thread))
            return True, f"spawned on {port}"

        monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
        try:
            report = await chrome_cdp.start_browser(visible=True)
        finally:
            for srv, thread in spawned_servers:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2.0)

        assert report["ok"] is True and report["port"] == free_candidate
        assert (profile / ".cdp-port.json").is_file()

    # Part 2: held_default is now free and fallback Chrome exited; launching on default removes stale .cdp-port.json.
    free_default = _free_loopback_port()
    monkeypatch.setattr(cdp_port, "DEFAULT_CDP_PORT", free_default)
    _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=free_default, profile=profile)
    spawned_servers = []
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", fake_spawn)
    try:
        report2 = await chrome_cdp.start_browser(visible=True)
    finally:
        for srv, thread in spawned_servers:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2.0)

    assert report2["ok"] is True and report2["port"] == free_default
    assert not (profile / ".cdp-port.json").exists()


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
async def test_open_page_uses_persisted_fallback_port_when_primary_is_held(monkeypatch, tmp_path):
    """Connector open_page attaches to the persisted READY fallback port instead of failing on held 9222."""
    profile = tmp_path / "scraping-profile"
    profile.mkdir()
    with _loopback_server(status=404) as held_primary, _loopback_server(version=True) as saved_port:
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": saved_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        _bind_chrome_cdp(monkeypatch, host="127.0.0.1", port=held_primary, profile=profile)
        monkeypatch.setenv("CHROME_CDP_PORT", "auto")
        monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")

        connected_urls: list[str] = []

        class FakePage:
            url = "https://example.com/"

            async def goto(self, _url: str, **_kwargs: object):
                return SimpleNamespace(status=200)

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def close(self) -> None:
                pass

            async def evaluate(self, _expr: str, _arg: object = None):
                return {"ok": True}

        class FakeContext:
            browser = None

            async def new_page(self) -> FakePage:
                return FakePage()

        class FakeBrowser:
            def __init__(self) -> None:
                self.contexts = [FakeContext()]

            async def close(self) -> None:
                pass

        @asynccontextmanager
        async def fake_playwright():
            async def connect_over_cdp(url: str, *, timeout: int):
                connected_urls.append(url)
                return FakeBrowser()

            yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect_over_cdp))

        monkeypatch.setattr(chrome_cdp, "async_playwright", fake_playwright)
        async with chrome_cdp.open_page("https://example.com/", wait_ms=0, allowed_hosts={"example.com"}) as page:
            assert page.url == "https://example.com/"

        assert connected_urls == [f"http://127.0.0.1:{saved_port}"]
        assert saved_port == chrome_cdp.CDP_PORT


@pytest.mark.req("R-CDP-PORT-FALLBACK.free-port-launch")
def test_range_parsing_and_bounds():
    from mcp_core.transport import cdp_port

    assert cdp_port.fallback_candidate_ports(environ={}) == tuple(range(9223, 9233))
    assert cdp_port.fallback_candidate_ports(environ={"CHROME_CDP_PORT_RANGE": "9240-9243"}) == (9240, 9241, 9242, 9243)
    assert cdp_port.fallback_candidate_ports(exclude={9241}, environ={"CHROME_CDP_PORT_RANGE": "9240,9241-9243"}) == (
        9240,
        9242,
        9243,
    )
    # Oversized or malformed ranges safely fall back to the bounded 9223..9232 default.
    assert cdp_port.fallback_candidate_ports(environ={"CHROME_CDP_PORT_RANGE": "1-1000"}) == tuple(range(9223, 9233))
    assert cdp_port.fallback_candidate_ports(environ={"CHROME_CDP_PORT_RANGE": "9250-9240"}) == tuple(range(9223, 9233))
    assert cdp_port.fallback_candidate_ports(environ={"CHROME_CDP_PORT_RANGE": "not-a-range"}) == tuple(
        range(9223, 9233)
    )


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
def test_symlink_port_file_is_refused_for_read_and_write(monkeypatch, tmp_path):
    from mcp_core.transport import cdp_port

    profile = tmp_path / "profile"
    profile.mkdir()
    target = profile / ".cdp-port.json"
    target.write_text(json.dumps({"port": 9225, "host": "127.0.0.1"}), encoding="utf-8")

    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == target or orig_is_symlink(self))
    assert cdp_port.read_persisted_port(profile) is None
    assert cdp_port.write_persisted_port(profile, 9226) is False
