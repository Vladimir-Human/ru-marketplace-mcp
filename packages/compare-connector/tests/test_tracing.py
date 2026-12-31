"""Request-scoped traces through the mounted comparison tools and real fault isolation."""
# START_MODULE_CONTRACT
# PURPOSE: Prove correlation under real per-store fan-out and nested basket work.
# SCOPE: In-memory MCP; replace only upstream searches, never start a network or browser transport.
# DEPENDS: pytest; FastMCP; compare_connector.server,adapt,isolation; mcp_core.tracing,pacing,errors.
# LINKS: M-COMPARE-ISOLATION; M-TRACING; R-TRACING; R-CACHE-AND-FAULT-ISOLATION.compare-isolation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_compare_prices_parallel_sources_retain_one_trace_and_typed_outcomes: Verify parallel parentage.
# test_compare_basket_distinguishes_cooldown_from_unhealthy_validation: Trace skips and validation separately.
# test_unknown_adapter_exception_has_a_safe_category_not_its_detail: Reject ad hoc error text.
# test_abandoned_call_closes_both_awaiting_sources_and_root: Drain and trace cancellation.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from compare_connector import isolation, server
from compare_connector.adapt import OfferBatch
from fastmcp import Client
from mcp_core.errors import ChallengeRequiredError, raise_tool_error
from mcp_core.pacing import host_cooldowns


@pytest.fixture(autouse=True)
def _local(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)


def _spans(folder):
    files = list(folder.glob("*.json"))
    assert len(files) == 1, "a single comparison must produce exactly one trace"
    raw = files[0].read_text(encoding="utf-8")
    assert "private" not in raw and "https://" not in raw
    records = json.loads(raw)["spans"]
    assert len({s["trace_id"] for s in records}) == 1
    assert len({s["span_id"] for s in records}) == len(records)
    seen = set()
    for row in records:
        assert row["parent_span_id"] in seen if seen else row["parent_span_id"] is None
        seen.add(row["span_id"])
    return records


@pytest.mark.req("R-TRACING.context", "R-TRACING.stages", "R-TRACING.metrics")
async def test_compare_prices_parallel_sources_retain_one_trace_and_typed_outcomes(monkeypatch, tmp_path):
    from mcp_core.tracing import current_trace, metrics_snapshot, span

    ready = asyncio.Barrier(2)

    async def search(query, limit):
        with span("extract"):
            await ready.wait()
            if current_trace().source == "ozon":
                raise_tool_error(ChallengeRequiredError("private detail", provider="ozon", challenge_type="captcha"))
        return []

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"wildberries": search, "ozon": search})
    before = metrics_snapshot()
    async with Client(server.mcp) as client:
        result = await client.call_tool("compare_prices", {"query": "private kettle", "sources": ["wb", "ozon"]})
    assert result.structured_content["complete"] is False
    assert result.structured_content["sources_ok"] == ["wildberries"]
    records = _spans(tmp_path)
    assert records[0]["tool"] == "compare_prices" and records[0]["status"] == "partial"
    sources = {s["source"]: s for s in records if s["stage"] == "source.request"}
    assert sources["wildberries"]["status"] == "ok" and sources["ozon"]["status"] == "blocked"
    assert sources["ozon"]["error_code"] == "challenge_required"
    assert sources["ozon"]["challenge_type"] == "captcha"
    children = [s for s in records if s["stage"] == "extract"]
    assert len(children) == 2 and all(c["parent_span_id"] == sources[c["source"]]["span_id"] for c in children)
    stats = metrics_snapshot()
    assert stats["incomplete"] == before["incomplete"] + 1
    assert stats["sources"]["ozon"]["latency_ms"]["p95"] >= 0
    assert stats["sources"]["ozon"]["errors"]["challenge_required"] >= 1


@pytest.mark.req("R-TRACING.stages", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_compare_basket_distinguishes_cooldown_from_unhealthy_validation(monkeypatch, tmp_path):
    async def unhealthy(query, limit):
        return OfferBatch([], SimpleNamespace(meta={"healthy": False}), region="private region")

    async def blocked(query, limit):
        pytest.fail("a paused source cannot perform I/O")

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"wildberries": unhealthy, "citilink": blocked})
    host_cooldowns().record_source("citilink", 60, reason="rate_limited", status_code=429)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "compare_basket", {"items": ["private cup", "private spoon"], "sources": ["wildberries", "citilink"]}
        )
    assert result.structured_content["complete"] is False
    records = _spans(tmp_path)
    assert records[0]["tool"] == "compare_basket" and records[0]["status"] == "partial"
    sources = [s for s in records if s["stage"] == "source.request"]
    assert sorted((s["source"], s["status"]) for s in sources) == [
        ("citilink", "skipped"),
        ("citilink", "skipped"),
        ("wildberries", "unhealthy"),
        ("wildberries", "unhealthy"),
    ]
    assert [s["error_code"] for s in sources if s["source"] == "citilink"] == ["rate_limited"] * 2
    invalid = [s for s in records if s["stage"] == "result.validate" and s.get("error_code") == "validation"]
    assert len(invalid) == 2 and all(s["source"] == "wildberries" for s in invalid)


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy")
async def test_unknown_adapter_exception_has_a_safe_category_not_its_detail(tmp_path):
    from mcp_core.tracing import trace_call

    async def crash():
        raise RuntimeError("private adapter failure")

    async with trace_call("compare_prices"):
        [(outcome, offers)] = await isolation.gather_sources(
            ["ozon"], lambda name: isolation.run_isolated_source(name, crash, timeout_s=5)
        )
    assert not offers and outcome.status == "error" and outcome.error_code is None
    (source,) = [row for row in _spans(tmp_path) if row["stage"] == "source.request"]
    assert source["status"] == "error" and source["error_code"] == "internal"


@pytest.mark.req("R-TRACING.context", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_abandoned_call_closes_both_awaiting_sources_and_root(tmp_path):
    from mcp_core.tracing import current_trace, trace_call

    started = asyncio.Barrier(3)

    async def wait(name):
        await started.wait()
        await asyncio.Event().wait()

    async def run():
        async with trace_call("compare_prices"):
            await isolation.gather_sources(["wildberries", "avito"], wait)

    task = asyncio.create_task(run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert current_trace() is None
    records = _spans(tmp_path)
    assert [r["status"] for r in records] == ["cancelled", "cancelled", "cancelled"]
