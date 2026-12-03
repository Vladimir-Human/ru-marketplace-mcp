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
