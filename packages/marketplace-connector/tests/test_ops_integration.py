"""Public operational diagnostics: no store traffic, browser or installed user configuration."""

import json

import pytest
from compare_connector import server
from fastmcp import Client
from marketplace_connector import cli
from mcp_core.cache import TTLCache


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck", "R-GOLDEN-BASELINES.replay")
def test_baseline_validation_is_available_in_the_installed_cli(capsys):
    assert cli.main(["baseline", "validate", "--catalog-only"]) == 0
    assert "51" in capsys.readouterr().out


@pytest.mark.req("R-TRACING.export", "R-MANAGED-LIFECYCLE.diagnostics")
def test_local_doctor_identifies_the_trace_sink_without_printing_a_path(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    assert cli.main(["doctor", "--local", "--no-cdp", "--json"]) == 0
    text = capsys.readouterr().out
    data = json.loads(text)
    assert data["observability"]["enabled"] and data["observability"]["local"] == "ready"
    assert data["observability"]["external"] == "disabled"
    assert "cleanup" in data and str(tmp_path) not in text


@pytest.mark.req("R-TRACING.context", "R-TRACING.stages", "R-TRACING.metrics", "R-TRACING.privacy")
async def test_complete_checkout_timeline_includes_counted_cache_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.delenv("MCP_TRACE_MAX_SPANS", raising=False)
    cache = TTLCache(ttl_s=90, max_entries=2)
    cache.set("private milk", True)

    async def memory_search(query, limit):
        cache.get(query)
        return []

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": memory_search})
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    async with Client(server.mcp) as client:
        await client.call_tool("compare_basket", {"items": ["private milk", "private apples"], "sources": ["metro"]})
    records = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("mcp-trace-*.json")]
    assert len(records) == 1 and "private" not in json.dumps(records)
    spans = records[0]["spans"]
    required = {
        "mcp.tool",
        "source.request",
        "request.normalize",
        "request.validate",
        "source.select",
        "match",
        "result.validate",
        "basket.optimize",
        "response.build",
        "cache",
    }
    assert required <= {s["stage"] for s in spans}
    hits = [s for s in spans if s["stage"] == "cache"]
    assert sorted(s["status"] for s in hits) == ["hit", "miss"]
    assert all(s["source"] == "metro" for s in hits)
    assert any(s.get("age_ms", -1) >= 0 for s in hits)


@pytest.mark.req("R-TRACING.stages", "R-TRACING.metrics")
@pytest.mark.parametrize(("variant", "price"), [("another-variant", 2004), ("4668084807", 4146)])
async def test_card_verification_records_the_decision_not_just_successful_io(monkeypatch, tmp_path, variant, price):
    from types import SimpleNamespace

    from mcp_core.tracing import metrics_snapshot

    async def card(*, product_id, include_reviews):
        return {"product_id": product_id, "sku_id": variant, "price_rub": price}

    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"yandex_market": SimpleNamespace(yandex_card=card)})
    initial = metrics_snapshot()["verification_errors"]
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "compare_verify_offer",
            {
                "source": "yandex_market",
                "product_id_or_url": "198679568",
                "expected_variant_id": "4668084807",
                "expected_price_rub": 2004,
            },
            raise_on_error=False,
        )
    assert result.is_error or result.structured_content["price_verification"]["matches"] is False
    doc = json.loads(next(tmp_path.glob("mcp-trace-*.json")).read_text(encoding="utf-8"))
    checks = [s for s in doc["spans"] if s["stage"] == "card.verify"]
    assert len(checks) == 1 and checks[0]["status"] == "error"
    assert metrics_snapshot()["verification_errors"] == initial + 1
