"""The live preflight command advises how to recover from a held CDP port."""

import sys
import tempfile
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from mcp_core.transport import chrome_cdp
from playwright import async_api

sys.path.insert(0, str(Path(__file__).parent))
import live_check


@pytest.mark.req("R-CDP-PORT-OWNER.preflight")
def test_preflight_gives_port_advice_for_a_404_listener(monkeypatch, capsys, tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    class FakeDriver:
        async def start(self):
            return SimpleNamespace(chromium=self)

        async def __aexit__(self):
            pass

        async def connect_over_cdp(self, url, *, timeout):
            # Preserve the version request and Playwright's failure type without Node.
            target = urlsplit(url)
            conn = HTTPConnection(target.netloc, timeout=timeout / 1000)
            try:
                conn.request("GET", "/json/version")
                assert conn.getresponse().status == 404
                raise async_api.Error("HTTP 404 from /json/version")
            finally:
                conn.close()

    monkeypatch.setattr(async_api, "async_playwright", FakeDriver)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        host, port = server.server_address
        monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
        monkeypatch.setattr(chrome_cdp, "CDP_PORT", port)
        monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{port}")
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            assert live_check.main(["preflight"]) == 4
        finally:
            server.shutdown()
            worker.join()

    err = capsys.readouterr().err
    assert "preflight temp: ok" in err and "preflight driver: ok" in err
    assert "preflight cdp: failed" in err
    assert f"127.0.0.1:{port}" in err
    assert "another program" in err.lower()
    assert "chrome://inspect" in err
    assert "CHROME_CDP_PORT" in err
    assert "stop the other listener" in err
    assert "marketplace-mcp browser start" not in err
