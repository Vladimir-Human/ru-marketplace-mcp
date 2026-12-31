"""Observe direct connector sends and helper-owned attempts without double counting.

START_MODULE_CONTRACT
PURPOSE: Prove the shared client measures sends outside the retry helpers without inventing retry ordinals.
SCOPE: Real client construction, direct sends, and both shared loops; HTTPX mock transport only.
DEPENDS: httpx, pytest, mcp_core.tracing, mcp_core.transport.http_tier.
LINKS: M-HTTP-TIER; M-TRACING; R-TRACING.stages; R-TRACING.metrics; R-TRACING.privacy.
END_MODULE_CONTRACT
START_MODULE_MAP
  _transport: Supply an offline transport underneath the unmodified client factory.
  test_direct_and_owned_sends_have_one_span_each: Correlate actual dispatch and completed spans.
  test_direct_send_records_failure_without_changing_it: Preserve classes and cancellation, omit details.
  test_unmodified_auchan_loop_uses_the_observed_builder: Trace real legacy sends without changing the connector.
END_MODULE_MAP
"""

import asyncio
import json

import httpx
import pytest
from mcp_core.tracing import current_trace, metrics_snapshot, trace_call
from mcp_core.transport.http_tier import build_client, get_text_budgeted, request_with_retries

PRIVATE = "unlisted-request-value"
URL = f"https://fixture.invalid/offer?q={PRIVATE}"


@pytest.fixture(autouse=True)
def local_trace(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)


def _transport(monkeypatch, handler):
    # Preserve the production factory, Client.send and all retry logic; replace
    # the wire below the client rather than mocking its responses at send().
    initialize = httpx.AsyncClient.__init__

    def offline(self, **kwargs):
        initialize(self, **kwargs, transport=httpx.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", offline)


def _attempts(folder):
    (path,) = folder.glob("mcp-trace-*.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    assert PRIVATE not in str(document) and "fixture.invalid" not in str(document)
    return [row for row in document["spans"] if row["stage"] == "http"]


@pytest.mark.req("R-TRACING.stages", "R-TRACING.metrics", "R-TRACING.privacy", "R-TRANSPORT")
async def test_direct_and_owned_sends_have_one_span_each(monkeypatch, tmp_path):
    seen = []
    replies = iter([429, 403, 503, 200, 200])

    def respond(request):
        seen.append(current_trace().span_id)
        return httpx.Response(next(replies), headers={"x-fixture": PRIVATE}, text=PRIVATE)

    _transport(monkeypatch, respond)
    before = metrics_snapshot()
    async with trace_call("auchan_search"), build_client(timeout_s=5) as client:
        root = current_trace()
        request = client.build_request("POST", URL, json={"search": PRIVATE})
        response = await client.send(request, stream=True)
        try:
            assert response.status_code == 429
        finally:
            await response.aclose()
        assert (await client.post(URL)).status_code == 403
        result = await request_with_retries(client, "GET", URL, max_bytes=128, retries=1, backoff_s=0)
        assert (result.status_code, result.text) == (200, PRIVATE)
        assert await get_text_budgeted(client, URL, max_bytes=128, wall_timeout_s=5) == (200, PRIVATE, None)
    attempts = _attempts(tmp_path)
    assert [entry["http_status"] for entry in attempts] == [429, 403, 503, 200, 200]
    assert [entry["span_id"] for entry in attempts] == seen
    assert all(row["duration_ns"] > 0 and row["parent_span_id"] == root.span_id for row in attempts)
    assert all(row["source"] == "auchan" for row in attempts)
    assert [row["status"] for row in attempts] == ["blocked", "blocked", "error", "ok", "ok"]
    assert [row["attempt"] for row in attempts[2:]] == [1, 2, 1]
    after = metrics_snapshot()
    assert after["http_429"] == before["http_429"] + 1
    assert after["retries"] == before["retries"] + 1


@pytest.mark.req("R-TRACING.context", "R-TRACING.stages", "R-TRACING.privacy")
@pytest.mark.parametrize(
    ("kind", "status", "code"),
    [
        (httpx.ReadTimeout, "timeout", "timeout"),
        (httpx.ConnectError, "error", "transport_down"),
        (asyncio.CancelledError, "cancelled", "cancelled"),
    ],
)
async def test_direct_send_records_failure_without_changing_it(monkeypatch, tmp_path, kind, status, code):
    original = kind(PRIVATE)

    def fail(request):
        raise original

    _transport(monkeypatch, fail)
    async with trace_call("lamoda_card"), build_client(timeout_s=5) as client:
        parent = current_trace()
        with pytest.raises(kind) as raised:
            await client.post(URL)
        assert raised.value is original and current_trace() == parent
    (attempt,) = _attempts(tmp_path)
    assert (attempt["status"], attempt["error_code"]) == (status, code)
    assert "http_status" not in attempt


@pytest.mark.req("R-TRACING.stages", "R-TRANSPORT")
async def test_unmodified_auchan_loop_uses_the_observed_builder(monkeypatch, tmp_path):
    from auchan_connector import server as auchan

    seen = []
    responses = iter([503, 200])

    def reply(request):
        seen.append(current_trace().span_id)
        return httpx.Response(next(responses), text=PRIVATE)

    monkeypatch.setattr(auchan, "_proxy", lambda: None)
    monkeypatch.setattr(auchan._limiter, "min_gap_s", 0)
    monkeypatch.setattr(auchan._settings, "net_retries", 1)
    monkeypatch.setattr(auchan._settings, "net_backoff_s", 0)
    _transport(monkeypatch, reply)
    async with trace_call("auchan_search"):
        assert await auchan._request_raw("GET", URL) == (200, PRIVATE)
    rows = _attempts(tmp_path)
    assert [row["http_status"] for row in rows] == [503, 200]
    assert [row["span_id"] for row in rows] == seen and len(set(seen)) == 2
