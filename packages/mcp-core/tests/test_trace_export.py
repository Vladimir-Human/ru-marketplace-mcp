"""Offline evidence for bounded local JSON and the optional SDK exporter adapter."""
# START_MODULE_CONTRACT
# PURPOSE: Exercise off-by-default export, sampling, label rejection, retention and optional OpenTelemetry.
# SCOPE: Temporary directories and an in-memory exporter; no telemetry service or browser.
# DEPENDS: mcp_core.tracing,trace_export; pytest; stdlib json,sys,types.
# LINKS: M-TRACING; M-TRACE-EXPORT; R-TRACING; R-SECRET-REDACTION; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_default_off_still_propagates_context_and_needs_no_sdk: Propagate IDs without opted-in sinks.
# test_retention_bounds_whole_traces_and_preserves_the_parent_chain: Keep bounded connected traces.
# test_private_labels_and_exception_text_cannot_cross_the_export_boundary: Reject raw labels.
# test_unavailable_exports_and_bad_sampling_never_change_the_call: Contain I/O failures.
# test_otel_span_export_matches_json_without_ambient_metadata: Check SDK conversion.
# END_MODULE_MAP

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _no_user_settings(monkeypatch):
    for key in ("DIR", "MAX_TRACES", "MAX_SPANS", "SAMPLE_RATE"):
        monkeypatch.delenv("MCP_TRACE_" + key, raising=False)


@pytest.mark.req("R-TRACING.export", "R-TRACING.context", "R-STDOUT")
async def test_default_off_still_propagates_context_and_needs_no_sdk(monkeypatch, capsys):
    from mcp_core.trace_export import get_trace, observability_status
    from mcp_core.tracing import current_trace, span, trace_call

    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
    async with trace_call("marketplace_sources"):
        parent = current_trace()
        assert parent is not None and not parent.sampled
        with span("source.select"):
            assert current_trace().parent_span_id == parent.span_id
    assert current_trace() is None and get_trace(parent.trace_id) is None
    assert observability_status()["local"] == observability_status()["external"] == "disabled"
    assert capsys.readouterr() == ("", "")


@pytest.mark.req("R-TRACING.export", "R-TRACING.context")
async def test_retention_bounds_whole_traces_and_preserves_the_parent_chain(monkeypatch, tmp_path):
    from mcp_core.trace_export import get_trace, observability_status
    from mcp_core.tracing import current_trace, span, trace_call

    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("MCP_TRACE_MAX_TRACES", "1")
    monkeypatch.setenv("MCP_TRACE_MAX_SPANS", "2")
    unrelated = tmp_path / "other.json"
    unrelated.write_text("unrelated")
    assert observability_status()["local"] == "ready"
    async with trace_call("compare_sources"):
        old = current_trace().trace_id
    assert get_trace(old)["trace_id"] == old
    async with trace_call("compare_prices"):
        latest = current_trace().trace_id
        with span("source.request", source="wb"):
            with span("extract"):
                pass
        with span("response.build"):
            pass
    assert get_trace(old) is None and get_trace("../other") is None
    assert unrelated.read_text() == "unrelated"
    trace = get_trace(latest)
    assert trace["dropped_spans"] == 2
    root, kept = trace["spans"]
    assert kept["parent_span_id"] == root["span_id"] and kept["source"] == "wildberries"
    assert trace == json.loads((tmp_path / f"mcp-trace-{latest}.json").read_text())


@pytest.mark.req("R-TRACING.privacy", "R-TRACING.export")
async def test_private_labels_and_exception_text_cannot_cross_the_export_boundary(monkeypatch, tmp_path, capsys):
    from mcp_core.trace_export import get_trace
    from mcp_core.tracing import current_trace, metrics_snapshot, span, trace_call

    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    private = "userstreet41"  # deliberately looks like a plausible low-cardinality label
    exc = RuntimeError(f"https://invalid.test/?q={private} Cookie: session={private}")
    with pytest.raises(RuntimeError) as caught:
        async with trace_call(private):
            trace_id = current_trace().trace_id
            with span(private, source=private, fallback=private) as unknown:
                unknown.set_status(private, error_code=private, challenge_type=private)
            with span("request.normalize"):
                raise exc
    assert caught.value is exc and current_trace() is None
    serialized = json.dumps([get_trace(trace_id), metrics_snapshot()])
    assert private not in serialized and "invalid.test" not in serialized and "Cookie" not in serialized
    assert private not in capsys.readouterr().err
    root, untrusted, failed = get_trace(trace_id)["spans"]
    assert root["tool"] == "unknown" and untrusted["stage"] == "unknown"
    assert failed["status"] == "error" and failed["error_code"] == "internal"


@pytest.mark.req("R-TRACING.export", "R-TRACING.privacy")
async def test_unavailable_exports_and_bad_sampling_never_change_the_call(monkeypatch, tmp_path, capsys):
    from mcp_core.trace_export import observability_status, use_otel_exporter
    from mcp_core.tracing import current_trace, trace_call

    path = tmp_path / "private-location"
    path.write_text("keep me")
    monkeypatch.setenv("MCP_TRACE_DIR", str(path))
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
    with use_otel_exporter(SimpleNamespace(export=lambda spans: pytest.fail("SDK is unavailable"))):
        state = observability_status()
        assert state["local"] == state["external"] == "unavailable"
        async with trace_call("decision_inspect"):
            assert current_trace() is not None
    assert path.read_text() == "keep me"
    assert "private-location" not in json.dumps(state) + capsys.readouterr().err
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    for rate in ("NaN", "-1", "2", "not-a-rate", "0"):
        monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", rate)
        async with trace_call("decision_inspect"):
            assert not current_trace().sampled
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.req("R-TRACING.export", "R-TRACING.privacy")
async def test_otel_span_export_matches_json_without_ambient_metadata(monkeypatch, tmp_path):
    from mcp_core.trace_export import get_trace, observability_status, use_otel_exporter
    from mcp_core.tracing import current_trace, span, trace_call

    # The SDK is intentionally optional; only its read-only containers are replaced.
    # IDs, flags, status objects and the entire conversion path use the real API.
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", SimpleNamespace(ReadableSpan=SimpleNamespace))
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.resources", SimpleNamespace(Resource=SimpleNamespace))
    monkeypatch.setitem(
        sys.modules, "opentelemetry.sdk.util.instrumentation", SimpleNamespace(InstrumentationScope=SimpleNamespace)
    )
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "host.name=privatehost")
    sent = []
    with use_otel_exporter(SimpleNamespace(export=sent.extend)):
        assert observability_status()["external"] == "configured"
        async with trace_call("wb_search"):
            trace_id = current_trace().trace_id
            with span("cdp.attach", fallback="transport_down") as attach:
                attach.set_status("timeout", error_code="timeout")
    async with trace_call("compare_prices"):
        pass
    root, child = sent
    first, second = get_trace(trace_id)["spans"]
    assert root.parent is None and child.parent == root.context
    for sdk, row in ((root, first), (child, second)):
        assert sdk.context.trace_id == int(trace_id, 16) and sdk.context.span_id == int(row["span_id"], 16)
        assert sdk.start_time == row["start_ns"] and sdk.end_time == sdk.start_time + row["duration_ns"]
        assert sdk.name == row["stage"] and sdk.context.trace_flags.sampled
        assert sdk.resource.attributes == {"service.name": "ru-marketplace-mcp"}
    assert child.status.status_code.name == "ERROR" and child.attributes["fallback"] == "transport_down"
    assert "privatehost" not in repr(sent)
