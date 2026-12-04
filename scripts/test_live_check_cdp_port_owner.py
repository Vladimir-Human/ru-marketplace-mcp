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


@pytest.mark.req("R-CDP-PORT-FALLBACK.persisted-reuse")
def test_preflight_connects_to_persisted_fallback_port_when_primary_is_held(monkeypatch, capsys, tmp_path):
    import json
    import time

    profile = tmp_path / "scraping-profile"
    profile.mkdir()

    class HeldHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    class ReadyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(
                {
                    "Browser": "Chrome/158.0.0.0",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{ready_port}/devtools/browser/fallback",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    class FakeBrowser:
        async def close(self):
            pass

    seen_urls: list[str] = []

    class FakeDriver:
        async def start(self):
            return SimpleNamespace(chromium=self)

        async def __aexit__(self):
            pass

        async def connect_over_cdp(self, url, *, timeout):
            seen_urls.append(url)
            target = urlsplit(url)
            conn = HTTPConnection(target.netloc, timeout=timeout / 1000)
            try:
                conn.request("GET", "/json/version")
                resp = conn.getresponse()
                if resp.status != 200:
                    raise async_api.Error(f"HTTP {resp.status} from /json/version")
                return FakeBrowser()
            finally:
                conn.close()

    monkeypatch.setattr(async_api, "async_playwright", FakeDriver)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("CHROME_CDP_PORT", "auto")
    monkeypatch.setenv("CHROME_CDP_PORT_FALLBACK", "1")
    with (
        HTTPServer(("127.0.0.1", 0), HeldHandler) as held_server,
        HTTPServer(("127.0.0.1", 0), ReadyHandler) as ready_server,
    ):
        host, held_port = held_server.server_address
        _, ready_port = ready_server.server_address
        (profile / ".cdp-port.json").write_text(
            json.dumps({"version": 1, "host": "127.0.0.1", "port": ready_port, "updated_at": time.time()}),
            encoding="utf-8",
        )
        monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
        monkeypatch.setattr(chrome_cdp, "CDP_PORT", held_port)
        monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{held_port}")
        monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
        monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
        if hasattr(chrome_cdp, "_active_fallback_port"):
            monkeypatch.setattr(chrome_cdp, "_active_fallback_port", None)
        t1 = Thread(target=held_server.serve_forever, kwargs={"poll_interval": 0.01})
        t2 = Thread(target=ready_server.serve_forever, kwargs={"poll_interval": 0.01})
        t1.start()
        t2.start()
        try:
            assert live_check.main(["preflight"]) == 0
        finally:
            held_server.shutdown()
            ready_server.shutdown()
            t1.join()
            t2.join()

    err = capsys.readouterr().err
    assert "preflight cdp: fixed" in err
    assert f"http://127.0.0.1:{ready_port}" in seen_urls
    assert ready_port == chrome_cdp.CDP_PORT
