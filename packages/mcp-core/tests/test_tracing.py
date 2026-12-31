"""Offline tracing evidence at real MCP dispatch and transport boundaries."""
# START_MODULE_CONTRACT
# PURPOSE: Verify request correlation, source attribution, failure lifetimes and allowlisted metrics.
# SCOPE: In-memory FastMCP dispatch; no live HTTP, browser, or external telemetry.
# DEPENDS: pytest; FastMCP; httpx; mcp_core.runtime,output_schema,logging,tracing,kit,transport.http_tier.
# LINKS: M-TRACING; M-LOGGING; M-RUNTIME; M-OUTPUT-SCHEMA; M-HTTP-TIER; M-KIT; R-TRACING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_mounted_invocation_is_single_and_correlates_stderr: Correlate mounted calls.
# test_replaced_stderr_cannot_echo_the_current_exception: Protect exception text when streams are replaced.
# test_runtime_tool_error_preserves_payload_but_never_exports_it: Keep tool errors out of traces.
# test_nested_incomplete_result_and_diagnostic_inputs_stay_separate: Observe nested partial answers.
# test_task_context_isolated_on_gather_thread_cancel_and_return: Isolate concurrent contexts.
# test_http_attempts_and_budgeted_timeout_exclude_request_and_response: Measure real HTTP attempts.
# test_browser_extraction_distinguishes_invalid_result_from_navigation: Separate extraction from validation.
# test_metrics_include_unsampled_calls_and_isolated_stage_outcomes: Count unsampled calls.
# test_curl_attempt_preserves_body_close_and_thread_parent: Trace capped synchronous I/O.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import io
import json
import re
from collections import deque
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp_core import kit, runtime
from mcp_core.errors import ChallengeRequiredError, raise_tool_error
from mcp_core.logging import log_event, make_stderr_logger
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.transport import http_tier

PRIVATE = "not-a-label-9432"


@pytest.fixture(autouse=True)
def _local_only(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)
    monkeypatch.delenv("MCP_TRACE_MAX_TRACES", raising=False)


def _read_one(folder):
    files = list(folder.glob("*.json"))
    assert len(files) == 1, "one JSON document per sampled MCP request, not per server mount"
    text = files[0].read_text(encoding="utf-8")
    assert PRIVATE not in text
    return json.loads(text)["spans"]


@pytest.mark.req("R-TRACING.context", "R-TRACING.privacy", "R-STDOUT")
async def test_mounted_invocation_is_single_and_correlates_stderr(tmp_path, capsys):
    child = FastMCP("child")

    @child.tool(name="yandex_eda_search")
    async def search(query: str) -> dict:
        log_event("search.started", query=query, url="https://test.invalid/" + query, logger_name="trace.test")
        return {"title": query}

    apply_compact_output_schemas(child)
    app = FastMCP("parent")
    app.mount(child)
    apply_compact_output_schemas(app)
    apply_compact_output_schemas(app)
    runtime.install_tool_error_middleware(app)
    async with Client(app) as client:
        reply = await client.call_tool("yandex_eda_search", {"query": PRIVATE})
    assert reply.structured_content == {"title": PRIVATE}
    (root,) = _read_one(tmp_path)
    assert (root["stage"], root["status"], root["source"]) == ("mcp.tool", "ok", "yandex_eda")
    assert root["tool"] == "yandex_eda_search" and root["parent_span_id"] is None
    assert re.fullmatch("[0-9a-f]{32}", root["trace_id"]) and int(root["trace_id"], 16)
    assert re.fullmatch("[0-9a-f]{16}", root["span_id"]) and int(root["span_id"], 16)
    streams = capsys.readouterr()
    assert not streams.out and PRIVATE not in streams.err
    message = next(json.loads(line)["msg"] for line in streams.err.splitlines() if "search.started" in line)
    assert (message["trace_id"], message["span_id"]) == (root["trace_id"], root["span_id"])


@pytest.mark.req("R-TRACING.privacy", "R-STDOUT")
def test_replaced_stderr_cannot_echo_the_current_exception(monkeypatch, capsys):
    # Cached stderr handlers survive stream replacement by an embedding host.
    logger = make_stderr_logger("trace.replaced")
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(logger.handlers[0], "stream", closed)
    try:
        raise RuntimeError(PRIVATE)
    except RuntimeError:
        log_event("probe", logger_name=logger.name)
    captured = capsys.readouterr()
    assert not captured.out and PRIVATE not in captured.err
    assert json.loads(captured.err)["msg"]["event"] == "probe"


@pytest.mark.req("R-TRACING.context", "R-TRACING.privacy", "R-ERROR-NEXT-STEP.boundary")
async def test_runtime_tool_error_preserves_payload_but_never_exports_it(tmp_path):
    app = FastMCP("runtime-only")

    @app.tool(name="wb_" + PRIVATE)
    async def probe() -> str:
        raise_tool_error(ChallengeRequiredError(PRIVATE, provider="wb", challenge_type="captcha"))

    runtime.install_tool_error_middleware(app)
    async with Client(app) as client:
        with pytest.raises(ToolError) as error:
            await client.call_tool("wb_" + PRIVATE, {})
    assert json.loads(str(error.value))["message"] == PRIVATE
    (root,) = _read_one(tmp_path)
    assert root["tool"] == "unknown" and root.get("source") is None
    assert (root["status"], root["error_code"], root["challenge_type"]) == ("blocked", "challenge_required", "captcha")


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-TRACING.metrics")
async def test_nested_incomplete_result_and_diagnostic_inputs_stay_separate(tmp_path, capsys):
    app = FastMCP("nested-comparison")

    @app.tool(name="compare_from_url")
    async def compare(url: str) -> dict:
        log_event(f"fetch GET {url}", input=url, detail=url, path=url, logger_name="trace.nested")
        return {"url": url, "comparison": {"complete": False}}

    apply_compact_output_schemas(app)
    url = "https://example.invalid/" + PRIVATE
    async with Client(app) as client:
        reply = await client.call_tool("compare_from_url", {"url": url})
    assert reply.structured_content == {"url": url, "comparison": {"complete": False}}
    (row,) = _read_one(tmp_path)
    assert row["status"] == "partial"
    captured = capsys.readouterr()
    assert "fetch GET" in captured.err and PRIVATE not in captured.err and not captured.out


@pytest.mark.req("R-TRACING.context")
async def test_task_context_isolated_on_gather_thread_cancel_and_return(tmp_path):
    from mcp_core.tracing import current_trace, span, trace_call

    together = asyncio.Barrier(2)

    async def request(tool):
        async with trace_call(tool):
            root = current_trace()
            ready = asyncio.Event()

            async def slow():
                with span("cdp.attach"):
                    ready.set()
                    await asyncio.Event().wait()

            pending = asyncio.create_task(slow())
            await ready.wait()
            with span("result.validate"):
                sibling = current_trace()
                await together.wait()
                assert await asyncio.to_thread(current_trace) == sibling
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert current_trace() == sibling
            assert current_trace() == root
        assert current_trace() is None
        return root.trace_id

    ids = await asyncio.gather(request("wb_search"), request("ozon_card"))
    assert len(set(ids)) == 2 and current_trace() is None
    for trace_id in ids:
        root, slow, sibling = json.loads((tmp_path / f"mcp-trace-{trace_id}.json").read_text())["spans"]
        assert {row["trace_id"] for row in (root, slow, sibling)} == {trace_id}
        assert len({row["span_id"] for row in (root, slow, sibling)}) == 3
        assert slow["parent_span_id"] == sibling["parent_span_id"] == root["span_id"]
        assert [row["status"] for row in (root, slow, sibling)] == ["ok", "cancelled", "ok"]
        assert root["start_ns"] <= slow["start_ns"] <= sibling["start_ns"]
        assert root["duration_ns"] >= slow["duration_ns"] > 0


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-CACHE-AND-FAULT-ISOLATION.no-retry-429")
async def test_http_attempts_and_budgeted_timeout_exclude_request_and_response(tmp_path):
    from mcp_core.tracing import trace_call

    def handle(request):
        if request.method == "GET":
            raise httpx.ReadTimeout(PRIVATE, request=request)
        return httpx.Response(next(statuses), text=PRIVATE)

    statuses = iter([503, 429])
    url = "https://example.invalid/?search=" + PRIVATE
    async with trace_call("wb_card"), httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        response = await http_tier.request_with_retries(
            client,
            "POST",
            url,
            max_bytes=100,
            headers={"Authorization": PRIVATE},
            json={"query": PRIVATE},
            backoff_s=0,
            retry_statuses=frozenset({503, 429}),
        )
        assert response.status_code == 429 and response.text == PRIVATE
        status, _, error = await http_tier.get_text_budgeted(client, url, max_bytes=100, wall_timeout_s=5, retries=0)
        assert status == 0 and error.startswith("timeout:")
    root, first, second, budgeted = _read_one(tmp_path)
    assert all(row["stage"] == "http" and row["source"] == "wildberries" for row in (first, second, budgeted))
    assert [row["attempt"] for row in (first, second, budgeted)] == [1, 2, 1]
    assert [row["http_status"] for row in (first, second)] == [503, 429]
    assert second["error_code"] == "rate_limited" and budgeted["error_code"] == "timeout"
    assert root["status"] == "ok"


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-CONNECTOR-KIT")
async def test_browser_extraction_distinguishes_invalid_result_from_navigation(monkeypatch, tmp_path):
    from mcp_core.tracing import trace_call
    from mcp_core.transport import chrome_cdp

    async def evaluate(script):
        return PRIVATE  # deliberately malformed extractor output, not marketplace markup

    @asynccontextmanager
    async def opened(*args, **kwargs):
        yield SimpleNamespace(evaluate=evaluate)

    async def wait():
        pass

    monkeypatch.setattr(chrome_cdp, "open_page", opened)
    with pytest.raises(ToolError, match="parser_drift"):
        async with trace_call("dns_search"):
            await kit.render_json(
                "https://example.invalid/" + PRIVATE,
                PRIVATE,
                0,
                lock=asyncio.Lock(),
                wait=wait,
                max_body_bytes=100,
                allowed_hosts=("example.invalid",),
            )
    rows = {row["stage"]: row for row in _read_one(tmp_path)}
    assert rows["browser.render"]["status"] == rows["extract"]["status"] == "ok"
    assert rows["extract"]["parent_span_id"] == rows["browser.render"]["span_id"]
    assert rows["result.validate"]["error_code"] == rows["mcp.tool"]["error_code"] == "parser_drift"


@pytest.mark.req("R-TRACING.metrics")
async def test_metrics_include_unsampled_calls_and_isolated_stage_outcomes(monkeypatch, tmp_path):
    from mcp_core import tracing
    from mcp_core.tracing import cache_lookup, metrics_snapshot, span, trace_call

    # Counts have deltas, percentiles do not. Isolate this real rolling age
    # window from cache hits accumulated elsewhere in the test process.
    monkeypatch.setattr(tracing, "_AGES", deque(maxlen=tracing._AGES.maxlen))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "0")
    before = metrics_snapshot()
    async with trace_call("compare_basket") as root:
        cache_lookup(False)
        cache_lookup(True, age_s=1.25)
        with span("browser.session", fallback="transport_down"):
            assert metrics_snapshot()["active_browser_sessions"] == before["active_browser_sessions"] + 1
        with span("card.verify") as stage:
            stage.set_status("error", error_code="verification")
        root.set_status("partial")
    with pytest.raises(TimeoutError):
        async with trace_call("compare_basket"):
            raise TimeoutError(PRIVATE)
    stats = metrics_snapshot()
    assert not list(tmp_path.iterdir())
    assert stats["active_browser_sessions"] == before["active_browser_sessions"]
    assert stats["retained_handoffs"] >= 0
    for counter in ("failed", "incomplete", "cache_hits", "cache_misses", "fallbacks", "verification_errors"):
        assert stats[counter] == before[counter] + 1
    assert stats["calls"] == before["calls"] + 2 and stats["succeeded"] == before["succeeded"] + 1
    assert 0 < stats["cache_hit_rate"] < 1 and stats["cache_age_ms"]["p99"] >= 1250
    assert stats["tools"]["compare_basket"]["calls"] >= 2
    latency = stats["latency_ms"]
    assert 0 <= latency["p50"] <= latency["p95"] <= latency["p99"]
    assert PRIVATE not in json.dumps(stats)


@pytest.mark.req("R-TRACING.stages", "R-CONNECTOR-KIT")
async def test_curl_attempt_preserves_body_close_and_thread_parent(tmp_path):
    from mcp_core.tracing import trace_call

    closed = []
    response = SimpleNamespace(
        status_code=403,
        encoding="utf-8",
        iter_content=lambda **kwargs: [PRIVATE.encode()],
        close=lambda: closed.append(1),
    )
    async with trace_call("avito_card"):
        result = await asyncio.to_thread(
            kit.sync_curl_get,
            "https://example.invalid/" + PRIVATE,
            get=lambda *args, **kwargs: response,
            headers={"Cookie": PRIVATE},
            impersonate=None,
            timeout=1,
            max_body_bytes=100,
        )
    assert result == (403, PRIVATE) and closed == [1]
    root, http = _read_one(tmp_path)
    assert http["parent_span_id"] == root["span_id"]
    assert (http["stage"], http["status"], http["http_status"]) == ("http", "blocked", 403)
