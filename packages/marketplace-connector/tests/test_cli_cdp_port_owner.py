"""Exercise the browser start and doctor messages against a non-CDP listener."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import AsyncMock, Mock

import pytest
from marketplace_connector import cli
from mcp_core.transport import chrome_cdp


@pytest.fixture
def held_port(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        host, port = server.server_address
        monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
        monkeypatch.setattr(chrome_cdp, "CDP_PORT", port)
        monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{port}")
        monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield port
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.req("R-CDP-PORT-OWNER.start")
def test_browser_start_cli_refuses_the_404_listener(held_port, monkeypatch, capsys):
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    code = cli.main(["browser", "start"])
    captured = capsys.readouterr()

    assert code == 1, captured.out + captured.err
    assert "already running" not in captured.out
    assert f"127.0.0.1:{held_port}" in captured.err
    assert "another program" in captured.err.lower()
    assert "chrome://inspect" in captured.err
    assert "CHROME_CDP_PORT" in captured.err
    assert "stop the other listener" in captured.err
    spawn.assert_not_called()


@pytest.mark.req("R-CDP-PORT-OWNER.doctor")
def test_doctor_gives_port_advice_instead_of_a_start_hint(held_port, monkeypatch, capsys):
    # Only the marketplace check and a misdirected Playwright attachment are faked.
    check = AsyncMock(return_value=("dns", "inconclusive", "offline", {"search": {"reason": "transport_down"}}))
    monkeypatch.setattr(cli, "_run_one_selfcheck", check)
    playwright = Mock(side_effect=RuntimeError("tried to attach to a non-CDP listener"))
    monkeypatch.setattr(chrome_cdp, "async_playwright", playwright)

    assert cli.main(["doctor", "dns"]) == 2
    out = capsys.readouterr().out
    assert f"127.0.0.1:{held_port}" in out
    assert "another program" in out.lower()
    assert "chrome://inspect" in out
    assert "CHROME_CDP_PORT" in out
    assert "stop the other listener" in out
    assert "browser start" not in out
    playwright.assert_not_called()


@pytest.mark.req("R-CDP-PORT-OWNER.status")
@pytest.mark.parametrize("command", ["status", "show"])
def test_browser_status_and_show_give_port_advice_instead_of_a_start_hint(held_port, capsys, command):
    code = cli.main(["browser", command])
    captured = capsys.readouterr()
    text = captured.out + captured.err

    assert code == 1, text
    assert f"127.0.0.1:{held_port}" in text
    assert "another program" in text.lower()
    assert "CHROME_CDP_PORT" in text
    assert "browser start" not in text


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
def test_cli_start_status_doctor_and_health_reuse_persisted_fallback_port(held_port, monkeypatch, capsys, tmp_path):
    """CLI browser start/status, doctor, and marketplace_health all follow a READY persisted fallback port."""
    import asyncio
    import json
    import time
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from marketplace_connector import server as mp_server

    profile = tmp_path / "scraping-profile"
    profile.mkdir()

    class ReadyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/json/version":
                body = json.dumps(
                    {
                        "Browser": "Chrome/158.0.0.0",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{ready_port}/devtools/browser/fallback",
                    }
                ).encode("utf-8")
                self.send_response(200)
            elif self.path in ("/json/list", "/json"):
                body = json.dumps([{"id": "page-1", "type": "page"}]).encode("utf-8")
                self.send_response(200)
            else:
                body = b""
                self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    monkeypatch.setenv("CHROME_CDP_PORT", "auto")
    monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
    monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    with HTTPServer(("127.0.0.1", 0), ReadyHandler) as ready_server:
        ready_port = ready_server.server_address[1]
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": ready_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        worker = Thread(target=ready_server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            # browser start reuses persisted port without spawning.
            assert cli.main(["browser", "start"]) == 0
            start_out = capsys.readouterr().out
            assert f"127.0.0.1:{ready_port}" in start_out
            assert "already running" in start_out

            # Reset to held primary port and verify marketplace_health reuses persisted port.
            monkeypatch.setattr(chrome_cdp, "CDP_PORT", held_port)
            monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://127.0.0.1:{held_port}")
            monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)
            health = asyncio.run(mp_server.marketplace_health())
            assert health.cdp["reachable"] is True
            assert health.cdp["port"] == ready_port
            assert health.cdp["page_targets"] == 1

            # Reset to held primary port and verify doctor reports reachable on persisted port.
            monkeypatch.setattr(chrome_cdp, "CDP_PORT", held_port)
            monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://127.0.0.1:{held_port}")
            monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)

            @asynccontextmanager
            async def fake_attach():
                yield SimpleNamespace(contexts=["ctx"])

            monkeypatch.setattr(chrome_cdp, "_attach_browser", fake_attach)
            check = AsyncMock(return_value=("dns", "success", "ok", {"search": {"status": "ok"}}))
            monkeypatch.setattr(cli, "_run_one_selfcheck", check)
            assert cli.main(["doctor", "dns"]) == 0
            doc_out = capsys.readouterr().out
            assert f"reachable on 127.0.0.1:{ready_port}" in doc_out
        finally:
            ready_server.shutdown()
            worker.join()

    spawn.assert_not_called()
