"""Exercise CDP port ownership over real loopback HTTP, without Chrome."""

import asyncio
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest
from mcp_core.errors import TransportDownError
from mcp_core.transport import chrome_cdp


@pytest.fixture
def endpoint(monkeypatch):
    reply = [404, b""]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = reply if self.path == "/json/version" else (404, b"")
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False) as server:
        server.server_bind()  # Reserve a free port without listening until requested.
        host, port = server.server_address
        monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
        monkeypatch.setattr(chrome_cdp, "CDP_PORT", port)
        monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{port}")
        monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
        monkeypatch.setattr(chrome_cdp, "STEALTH", False)
        monkeypatch.setattr(chrome_cdp, "_AUTOSTART_LOCK", asyncio.Lock())
        monkeypatch.setattr(chrome_cdp, "_autostart_failure", None)
        worker = None

        def listen(status=404, body=b""):
            nonlocal worker
            reply[:] = [status, body]
            server.server_activate()
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()

        try:
            yield port, listen
        finally:
            if worker is not None:
                server.shutdown()
                worker.join()


def assert_held_port_advice(reason: str, port: int) -> None:
    assert str(port) in reason
    assert "another program" in reason.lower()
    assert "chrome://inspect" in reason
    assert "CHROME_CDP_PORT" in reason
    assert "stop the other listener" in reason


@pytest.mark.req("R-CDP-PORT-OWNER.start")
@pytest.mark.parametrize("status,body", [(404, b""), (200, b"{}"), (200, b"not JSON"), (200, b"[]")])
async def test_start_refuses_a_port_that_is_not_devtools(endpoint, monkeypatch, status, body):
    port, listen = endpoint
    listen(status, body)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    report = await chrome_cdp.start_browser()

    assert report["already_running"] is False, report
    assert report["ok"] is False and report["started"] is False
    spawn.assert_not_called()
    assert_held_port_advice(report["reason"], port)


@pytest.mark.req("R-CDP-PORT-OWNER.autostart")
async def test_connector_refuses_a_held_port_before_attachment(endpoint, monkeypatch, tmp_path):
    port, listen = endpoint
    listen()
    profile = str(tmp_path / "private-profile")
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", profile)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    playwright = Mock(side_effect=AssertionError("tried to attach Playwright to the non-CDP listener"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)
    monkeypatch.setattr(chrome_cdp, "async_playwright", playwright)

    with pytest.raises(TransportDownError) as exc:
        async with chrome_cdp.get_browser():
            pytest.fail("a non-CDP listener yielded a browser")

    assert exc.value.code == "transport_down"
    assert_held_port_advice(str(exc.value), port)
    assert profile not in str(exc.value)
    spawn.assert_not_called()
    playwright.assert_not_called()


@pytest.mark.req("R-CDP-PORT-OWNER.ready")
@pytest.mark.parametrize("already_running", [True, False], ids=["devtools", "free"])
async def test_devtools_is_reused_and_a_free_port_still_autostarts(endpoint, monkeypatch, already_running):
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()

    def fake_spawn():
        listen(200, version)
        return True, "spawned test endpoint"

    spawn = Mock(side_effect=fake_spawn)
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)
    if already_running:
        listen(200, version)
        report = await chrome_cdp.start_browser()
        assert report["ok"] is True and report["already_running"] is True and report["started"] is False
        assert await chrome_cdp._ensure_cdp_running() == (True, "already running")
        spawn.assert_not_called()
    else:
        assert await chrome_cdp._ensure_cdp_running() == (True, "spawned test endpoint")
        spawn.assert_called_once_with()
