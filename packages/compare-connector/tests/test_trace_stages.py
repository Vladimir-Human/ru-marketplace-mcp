"""Evidence from the actual Metro connector, native parser, comparison adapter and MCP request.

START_MODULE_CONTRACT
PURPOSE: Distinguish transport, extraction, offer conversion and validation through compare_prices.
SCOPE: Offline GraphQL mock transport and committed Metro data; no adapter or telemetry stubs.
DEPENDS: pytest, httpx, fastmcp, metro_connector.server, compare_connector.server, mcp_core.tracing.
LINKS: M-TRACING; M-HTTP-TIER; M-METRO; M-COMPARE-ISOLATION; R-TRACING.stages; R-TRACING.privacy.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_retry_then_success_times_the_real_adapter: Assert trace order, parentage, counts and unaltered price.
  test_failures_stop_at_the_responsible_stage: No fabricated work after 429, transport timeout or parser drift.
  test_malformed_json_is_not_a_transport_failure: Split wire decoding from native extraction.
  test_bad_native_result_is_a_normalization_failure: Attribute an incompatible native field to the real adapter.
  test_all_registered_adapters_change_stage_after_the_read: Check the actual first item access in every adapter.
  test_cancelled_card_closes_its_normalization_scope: Observe real unwinding through an adapter's secondary read.
END_MODULE_MAP
"""

import asyncio
import json
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from compare_connector import server
from fastmcp import Client
from mcp_core.cache import TTLCache
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import BY_NAME
from mcp_core.tracing import current_trace, metrics_snapshot
from metro_connector import server as metro

FIXTURE = Path(__file__).resolve().parents[2] / "metro-connector/tests/fixtures/search_milk_live.json"
PRIVATE = "unlisted-graphql-value"
QUERY = "молоко 3.2%"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,compare")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setattr(metro, "_proxy", lambda: None)
    monkeypatch.setattr(metro, "_cache", TTLCache(ttl_s=180))
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(metro._settings, "net_retries", 1)
    monkeypatch.setattr(metro._settings, "net_backoff_s", 0.0)
    monkeypatch.setattr(metro._limiter, "min_gap_s", 0.0)


def _wire(monkeypatch, *responses):
    sent = []
    sequence = iter(responses)

    def respond(request):
        assert request.method == "POST" and str(request.url) == metro.GRAPHQL_URL
        sent.append(current_trace().span_id)
        reply = next(sequence)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def offline(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    monkeypatch.setattr(metro, "build_client", offline)
    return sent


async def _compare(folder):
    async with Client(server.mcp) as client:
        result = await client.call_tool("compare_prices", {"sources": ["metro"], "query": QUERY, "per_source_limit": 4})
    (path,) = folder.glob("mcp-trace-*.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    for value in (PRIVATE, "молоко", "metro-cc.ru", "search_milk", "ekoniva", "x-fixture", "Retry-After"):
        assert value not in str(document)
    records = document["spans"]
    (source,) = [s for s in records if s["stage"] == "source.request"]
    assert source["source"] == "metro" and source["trace_id"] == records[0]["trace_id"]
    children = [s for s in records if s["parent_span_id"] == source["span_id"]]
    assert all(s["source"] == "metro" and s["trace_id"] == source["trace_id"] for s in children)
    return result.structured_content, children


@pytest.mark.req("R-TRACING.stages", "R-TRACING.metrics", "R-TRACING.privacy", "R-METRO-CONNECTOR.prices")
async def test_retry_then_success_times_the_real_adapter(monkeypatch, tmp_path):
    sent = _wire(
        monkeypatch,
        httpx.Response(503, text=PRIVATE),
        httpx.Response(200, content=FIXTURE.read_bytes(), headers={"x-fixture": PRIVATE}),
    )
    before = metrics_snapshot()
    payload, children = await _compare(tmp_path)
    assert payload["complete"] and payload["sources_ok"] == ["metro"]
    assert any(o["product_id"] == "3-2-prof-line-ekoniva-bzmzh-1l" and o["price_rub"] == 119 for o in payload["offers"])
    attempts = [s for s in children if s["stage"] == "http"]
    assert [s["span_id"] for s in attempts] == sent and len(sent) == 2
    assert [(s["attempt"], s["http_status"], s["status"]) for s in attempts] == [(1, 503, "error"), (2, 200, "ok")]
    (extracted,) = [s for s in children if s["stage"] == "extract"]
    (normalized,) = [s for s in children if s["stage"] == "result.normalize"]
    (validated,) = [s for s in children if s["stage"] == "result.validate"]
    assert extracted["status"] == normalized["status"] == validated["status"] == "ok"
    ordered = [*attempts, extracted, normalized, validated]
    assert all(row["duration_ns"] > 0 for row in ordered)
    assert all(a["start_ns"] + a["duration_ns"] <= b["start_ns"] for a, b in pairwise(ordered))
    assert metrics_snapshot()["retries"] == before["retries"] + 1


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-METRO-CONNECTOR.isolation", "R-TRANSPORT")
@pytest.mark.parametrize("cause", ["rate_limited", "timeout", "parser_drift"])
async def test_failures_stop_at_the_responsible_stage(monkeypatch, tmp_path, cause):
    if cause == "rate_limited":
        sent = _wire(monkeypatch, httpx.Response(429, headers={"Retry-After": "45"}, text=PRIVATE))
    elif cause == "timeout":
        sent = _wire(monkeypatch, httpx.ReadTimeout(PRIVATE), httpx.ReadTimeout(PRIVATE))
    else:
        damaged = json.loads(FIXTURE.read_bytes())
        del damaged["data"]["search"]["products"]["products"]
        sent = _wire(monkeypatch, httpx.Response(200, json=damaged))
    before = metrics_snapshot()
    payload, children = await _compare(tmp_path)
    assert not payload["complete"] and payload["source_outcomes"][0]["error_code"] == cause
    attempts = [s for s in children if s["stage"] == "http"]
    assert [s["span_id"] for s in attempts] == sent and len(sent) == (2 if cause == "timeout" else 1)
    assert all(s["stage"] not in {"result.normalize", "result.validate"} for s in children)
    if cause == "parser_drift":
        (failed,) = [s for s in children if s["stage"] == "extract"]
        assert failed["error_code"] == cause and attempts[0]["status"] == "ok"
    else:
        assert not any(s["stage"] == "extract" for s in children)
        assert all(s["error_code"] == cause for s in attempts)
    after = metrics_snapshot()
    assert after["retries"] - before["retries"] == (cause == "timeout")
    if cause == "rate_limited":
        assert attempts[0]["http_status"] == 429 and attempts[0]["status"] == "blocked"
        assert after["http_429"] == before["http_429"] + 1
        assert host_cooldowns().active(metro.API_HOST) is not None


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-DRIFT")
async def test_malformed_json_is_not_a_transport_failure(monkeypatch, tmp_path):
    _wire(monkeypatch, httpx.Response(200, content=FIXTURE.read_bytes()[:128]))
    payload, children = await _compare(tmp_path)
    assert payload["source_outcomes"][0]["error_code"] == "parser_drift"
    (decoded,) = [s for s in children if s["stage"] == "response.decode"]
    assert decoded["error_code"] == "parser_drift"
    assert not any(s["stage"] in {"extract", "result.normalize", "result.validate"} for s in children)


@pytest.mark.req("R-TRACING.stages", "R-TRACING.privacy", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_bad_native_result_is_a_normalization_failure(monkeypatch, tmp_path):
    # Contract fault at the native-tool boundary: the native parser usually
    # ensures brand is text. Leave the whole adapter and its MarketOffer validation real.
    rows = metro.parser.parse_search_payload(json.loads(FIXTURE.read_bytes()))["items"]
    broken = rows[0].model_copy(update={"brand": [PRIVATE]})

    async def incompatible(**kwargs):
        return metro.MetroSearchResponse(store_id=10, items=[broken])

    monkeypatch.setattr(metro, "metro_search", incompatible)
    payload, children = await _compare(tmp_path)
    assert payload["source_outcomes"][0]["status"] == "error" and not payload["offers"]
    (failed,) = [row for row in children if row["stage"] == "result.normalize"]
    assert (failed["status"], failed["error_code"]) == ("error", "validation")
    assert all(row["stage"] not in {"http", "result.validate"} for row in children)


@pytest.mark.req("R-TRACING.stages", "R-TRACING.context")
async def test_all_registered_adapters_change_stage_after_the_read(monkeypatch, tmp_path):
    # One minimal response at the native-tool boundary, not a mock adapter.
    # Observe where each real adapter reads its first field, even for no results.
    seen = {}

    class EmptySearch:
        @property
        def items(self):
            ctx = current_trace()
            seen[ctx.source] = (ctx.stage, ctx.span_id)
            return []

    async def native(**kwargs):
        assert current_trace().stage == "source.request"
        return EmptySearch()

    names = list(server._SEARCH_IMPLS)
    endpoints = {name: SimpleNamespace(**{BY_NAME[name].listing_tool: native}) for name in names}
    monkeypatch.setattr(server, "SOURCES", endpoints)
    monkeypatch.delenv("MARKETPLACE_SOURCES")
    async with Client(server.mcp) as client:
        result = await client.call_tool("compare_prices", {"sources": names, "query": QUERY})
    assert result.structured_content["complete"] and set(seen) == set(names)
    assert {stage for stage, _ in seen.values()} == {"result.normalize"}
    (path,) = tmp_path.glob("mcp-trace-*.json")
    spans = json.loads(path.read_text(encoding="utf-8"))["spans"]
    requests = {s["source"]: s["span_id"] for s in spans if s["stage"] == "source.request"}
    normalized = [s for s in spans if s["stage"] == "result.normalize"]
    assert len(normalized) == len(names)
    for row in normalized:
        assert row["span_id"] == seen[row["source"]][1]
        assert row["parent_span_id"] == requests[row["source"]]


@pytest.mark.req("R-TRACING.stages", "R-TRACING.context", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_cancelled_card_closes_its_normalization_scope(monkeypatch, tmp_path):
    from ozon_connector.models_output import OzonSearchItemOut, OzonSearchResponse

    async def tile(**kwargs):
        return OzonSearchResponse(
            items=[OzonSearchItemOut(sku="1980467719", title="Apple iPhone 16 128GB", price=64532)]
        )

    async def cancelled(**kwargs):
        raise asyncio.CancelledError(PRIVATE)

    monkeypatch.setenv("MARKETPLACE_SOURCES", "ozon,compare")
    monkeypatch.setitem(server.SOURCES, "ozon", SimpleNamespace(ozon_search=tile, ozon_card=cancelled))
    async with Client(server.mcp) as client:
        result = await client.call_tool("compare_prices", {"sources": ["ozon"], "query": "iphone 16 128gb"})
    assert (
        not result.structured_content["complete"]
        and result.structured_content["source_outcomes"][0]["status"] == "timeout"
    )
    (path,) = tmp_path.glob("mcp-trace-*.json")
    spans = json.loads(path.read_text(encoding="utf-8"))["spans"]
    assert PRIVATE not in str(spans)
    (normalized,) = [s for s in spans if s["stage"] == "result.normalize"]
    (card,) = [s for s in spans if s["stage"] == "card.verify"]
    assert card["parent_span_id"] == normalized["span_id"]
    assert card["status"] == normalized["status"] == "cancelled"
    assert not any(s["stage"] == "result.validate" for s in spans)
