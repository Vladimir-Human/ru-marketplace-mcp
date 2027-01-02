"""Distinguish local fixture arrivals from the surrounding MCP clock without recording request data.
START_MODULE_CONTRACT
PURPOSE: Verify that an over-budget call can still be diagnosed and repeat POSTs remain visible.
SCOPE: Disposable loopback origin only. No browser, external connection or credentials.
DEPENDS: pytest; sibling fixture_server; stdlib http.client, ssl, time.
LINKS: M-CDP-SIM, R-CDP-SIM-INFRA.timing.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_timing_summary: Count every local request and forget all samples between scenarios.
END_MODULE_MAP
"""

import http.client
import ssl
import time

import pytest

from .fixture_server import FixtureServer, Reply

pytestmark = [pytest.mark.cdp, pytest.mark.cdp_sim]


@pytest.mark.req("R-CDP-SIM-INFRA.timing")
def test_timing_summary():
    with FixtureServer() as server:
        origin = "timing.example.invalid"
        for method in ("GET", "OPTIONS", "POST"):
            server.route(origin, "/private", Reply(None, status=403), method=method)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # This local server uses a throwaway certificate.
        conn = http.client.HTTPSConnection("127.0.0.1", server.port, context=context, timeout=3)
        started = time.monotonic()
        try:
            for method in ("GET", "OPTIONS", "POST", "POST"):
                conn.request(method, "/private?q=not-for-the-summary", headers={"Host": origin})
                response = conn.getresponse()
                assert response.status == 403
                response.read()
        finally:
            conn.close()
        evidence = server.timing(started, time.monotonic() - started)
        assert set(evidence) == {
            "total_ms",
            "first_get_ms",
            "first_options_ms",
            "first_post_ms",
            "posts",
            "scripted_post_403",
        }
        assert all(type(v) is int and v >= 0 for v in evidence.values())
        assert (
            evidence["first_get_ms"]
            <= evidence["first_options_ms"]
            <= evidence["first_post_ms"]
            <= evidence["total_ms"]
        )
        assert evidence["posts"] == evidence["scripted_post_403"] == 2
        server.reset()
        assert server.timing(started, 0.0) == {"total_ms": 0, "posts": 0, "scripted_post_403": 0}


@pytest.mark.req("R-CDP-SIM-INFRA.timing")
def test_post_count_is_not_the_scripted_refusal_count():
    with FixtureServer() as server:
        origin = "mixed.example.invalid"
        server.route(origin, "/mixed", Reply(None, status=403), Reply(None, status=200), method="POST")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # Disposable loopback fixture only.
        conn = http.client.HTTPSConnection("127.0.0.1", server.port, context=context, timeout=3)
        started = time.monotonic()
        try:
            for expected in (403, 200):
                conn.request("POST", "/mixed", headers={"Host": origin})
                response = conn.getresponse()
                assert response.status == expected
                response.read()
        finally:
            conn.close()
        evidence = server.timing(started, time.monotonic() - started)
        assert evidence["posts"] == 2 and evidence["scripted_post_403"] == 1
