"""Cian's search under a page that wraps window.fetch, over real loopback HTTPS/CDP.

START_MODULE_CONTRACT
PURPOSE: Prove R-CIAN-NATIVE-FETCH.wrapped: a captcha demand from the search API reaches cian_search at once
         even when the page's own fetch holds a 403 answer open, in the Playwright and the raw CDP path.
SCOPE: One public cian_search MCP call; the page and the API answer are committed fixtures served on loopback.
DEPENDS: FastMCP; pytest; sibling fixture_server; stdlib json, time.
LINKS: M-CDP-SIM, M-CIAN, R-CIAN-NATIVE-FETCH, R-CIAN-CAPTCHA; live run on the owner's machine 2026-12-02.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_cian_captcha_demand_answers_at_once_under_a_wrapped_fetch: challenge_required well inside CIAN_TIMEOUT.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import time

import pytest
from fastmcp import Client

from .fixture_server import Reply

pytestmark = [pytest.mark.cdp, pytest.mark.cdp_sim]
API_HOST, API_PATH = "api.cian.ru", "/search-offers/v2/search-offers-desktop/"
CORS = (("Access-Control-Allow-Origin", "https://www.cian.ru"), ("Access-Control-Allow-Credentials", "true"))
TIMEOUT_S = 10.0


@pytest.mark.req("R-CIAN-NATIVE-FETCH.wrapped")
async def test_cian_captcha_demand_answers_at_once_under_a_wrapped_fetch(
    cdp_sim, connector, monkeypatch, record_sim_timing
):
    server = cdp_sim.server
    server.route("www.cian.ru", "/", Reply("cian_home_wrapped_fetch"))
    preflight = Reply(None, status=204, headers=(*CORS, ("Access-Control-Allow-Headers", "content-type")))
    server.route(API_HOST, API_PATH, preflight, method="OPTIONS")
    server.route(API_HOST, API_PATH, Reply("cian_captcha", status=403, headers=CORS), method="POST")
    cian = connector("cian")
    monkeypatch.setattr(cian.module, "TIMEOUT", TIMEOUT_S)

    started = time.monotonic()
    async with Client(cian.module.mcp) as client:
        result = await client.call_tool(
            "cian_search", {"deal": "rent", "offer_type": "flat", "rooms": [1]}, raise_on_error=False
        )
    elapsed = time.monotonic() - started
    record_sim_timing(cdp_sim.mode, server.timing(started, elapsed))

    assert result.is_error
    error = json.loads(result.content[0].text)
    # Before the fix the page's wrapped fetch never settled: transport_down after CIAN_TIMEOUT.
    assert error["error"] == "challenge_required", error
    assert error["provider"] == "cian"
    assert elapsed < TIMEOUT_S - 2, f"the call took {elapsed:.1f} s of its {TIMEOUT_S:g} s budget"
    posts = [entry for entry in server.requests if entry.host == API_HOST and entry.method == "POST"]
    assert len(posts) == 1 and posts[0].status == 403 and posts[0].fixture == "cian_captcha"
