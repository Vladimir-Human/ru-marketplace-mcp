"""Opt-in trace sinks. Only finished, allowlisted span records reach this module.

``MCP_TRACE_DIR`` enables one local JSON file per sampled request. An embedding
operator may instead (or also) scope an SDK ``SpanExporter`` to the server:
``with use_otel_exporter(OTLPSpanExporter(...)): ...``. The operator owns its
endpoint, timeout and shutdown. No global tracer, ambient exporter, headers,
instrumentation, exception recording or resource discovery is enabled here.
"""
# START_MODULE_CONTRACT
# PURPOSE: Bound local JSON retention, look up one trace, and adapt safe records to an optional OpenTelemetry exporter.
# SCOPE: Operator configuration only; no connector imports, remote discovery, raw log forwarding or stdout.
# DEPENDS: stdlib; opentelemetry API and SDK only inside explicitly enabled external export.
# LINKS: M-TRACE-EXPORT; M-TRACING; R-TRACING.export; R-TRACING.privacy; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# TraceConfig: Snapshot the sinks, sampling probability and bounds once per root.
# use_otel_exporter: Opt in to a caller-owned SDK SpanExporter (including OTLP) in this context.
# observability_status: Report configuration and local availability without connecting or exposing paths.
# get_trace: Read one completed trace by generated id, never an arbitrary supplied path.
# _write_local: Atomically publish a complete document, evicting only older trace files.
# _send_otel: Preserve the JSON IDs, parents and timings with explicit resource attributes.
# _export_trace: Keep each sink failure isolated from the tool and the other sink.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

__all__ = ["get_trace", "observability_status", "use_otel_exporter"]


class SpanExporter(Protocol):
    def export(self, spans: Sequence[Any]) -> object: ...


_EXPORTER: ContextVar[SpanExporter | None] = ContextVar("mcp_trace_exporter", default=None)
_LOCAL_LOCK = threading.Lock()
_TRACE_FILE = re.compile(r"mcp-trace-[0-9a-f]{32}[.]json")
_MAX_SPANS = 4096


@contextmanager
def use_otel_exporter(exporter: SpanExporter | None) -> Iterator[None]:
    """Only explicit server-side opt-in enables external export; pass None to suspend it."""
    token = _EXPORTER.set(exporter)
    try:
        yield
    finally:
        _EXPORTER.reset(token)


# START_BLOCK_CONFIGURATION
@dataclass(frozen=True, slots=True)
class TraceConfig:
    directory: Path | None
    exporter: SpanExporter | None
    sample_rate: float
    max_traces: int
    max_spans: int

    @classmethod
    def resolve(cls, env: Mapping[str, str] | None = None) -> TraceConfig:
        settings = os.environ if env is None else env

        def bound(key: str, default: int, limit: int) -> int:
            try:
                return min(limit, max(1, int(settings.get(key, str(default)))))
            except ValueError:
                return default

        path = settings.get("MCP_TRACE_DIR", "").strip()
        try:
            rate = float(settings.get("MCP_TRACE_SAMPLE_RATE", "1"))
        except ValueError:
            rate = 0.0
        return cls(
            Path(path) if path else None,
            _EXPORTER.get(),
            rate if math.isfinite(rate) and 0.0 <= rate <= 1.0 else 0.0,
            bound("MCP_TRACE_MAX_TRACES", 64, 1024),
            bound("MCP_TRACE_MAX_SPANS", 1024, _MAX_SPANS),
        )

    def samples(self, trace_id: str) -> bool:
        # The random high bits belong to the whole request, not any particular stage.
        return (self.directory is not None or self.exporter is not None) and int(
            trace_id[:12], 16
        ) < self.sample_rate * 2**48


def _sdk() -> tuple[Any, Any, Any, Any]:
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope

    return trace, Resource, ReadableSpan, InstrumentationScope


def observability_status(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Doctor evidence only: a configured exporter is not a claim of collector reachability."""
    config = TraceConfig.resolve(env)
    local = external = "disabled"
    if config.directory is not None:
        local = "unavailable"
        try:
            target = config.directory if config.directory.exists() else config.directory.parent
            if target.is_dir() and os.access(target, os.W_OK | os.X_OK):
                local = "ready"
        except (OSError, ValueError):
            pass
    if config.exporter is not None:
        external = "unavailable"
        try:
            _sdk()
            if callable(getattr(config.exporter, "export", None)):
                external = "configured"
        except Exception:
            pass
    return {
        "enabled": local != "disabled" or external != "disabled",
        "local": local,
        "external": external,
        "sample_rate": config.sample_rate,
        "max_traces": config.max_traces,
        "max_spans": config.max_spans,
    }


# END_BLOCK_CONFIGURATION
# START_BLOCK_LOCAL_TRACES
def get_trace(trace_id: str, *, env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """Read a trace locally, never from a client-selected filename or an external service."""
    directory = TraceConfig.resolve(env).directory
    if directory is None or type(trace_id) is not str or not re.fullmatch("[0-9a-f]{32}", trace_id):
        return None
    path = directory / f"mcp-trace-{trace_id}.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        # A complete record with every label set is smaller than 1 KiB.
        limit = (_MAX_SPANS + 1) * 1024
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        value = json.loads(raw) if len(raw) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(value, dict) and value.get("trace_id") == trace_id and isinstance(value.get("spans"), list):
        return value
    return None


def _write_local(directory: Path, document: dict[str, Any], keep: int) -> None:
    if not re.fullmatch("[0-9a-f]{32}", document["trace_id"]):
        raise ValueError("Invalid trace ID")
    path = directory / f"mcp-trace-{document['trace_id']}.json"
    with _LOCAL_LOCK:
        directory.mkdir(mode=0o700, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as stream:
                tmp = Path(stream.name)
                json.dump(document, stream, allow_nan=False, separators=(",", ":"))
            os.replace(tmp, path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        older = [
            item
            for item in directory.glob("mcp-trace-*.json")
            if item != path and _TRACE_FILE.fullmatch(item.name) and not item.is_symlink() and item.is_file()
        ]
        if len(older) >= keep:
            older.sort(key=lambda item: item.stat().st_mtime_ns, reverse=True)
            for expired in older[keep - 1 :]:
                expired.unlink(missing_ok=True)


# END_BLOCK_LOCAL_TRACES
# START_BLOCK_OPTIONAL_EXPORT
def _send_otel(exporter: SpanExporter, document: dict[str, Any]) -> None:
    api, Resource, ReadableSpan, InstrumentationScope = _sdk()
    # Resource.create would also collect ambient resource attributes. Never attach
    # global metadata, baggage, error descriptions, exception events or stack traces.
    resource = Resource(attributes={"service.name": "ru-marketplace-mcp"})
    scope = InstrumentationScope(name="mcp_core")
    flags = api.TraceFlags(api.TraceFlags.SAMPLED)

    def context(span_id: str) -> Any:
        return api.SpanContext(int(document["trace_id"], 16), int(span_id, 16), is_remote=False, trace_flags=flags)

    spans = []
    for row in document["spans"]:
        status = api.StatusCode.OK if row["status"] in {"ok", "partial", "hit", "miss"} else api.StatusCode.ERROR
        spans.append(
            ReadableSpan(
                name=row["stage"],
                context=context(row["span_id"]),
                parent=context(row["parent_span_id"]) if row["parent_span_id"] else None,
                resource=resource,
                instrumentation_scope=scope,
                status=api.Status(status),
                start_time=row["start_ns"],
                end_time=row["start_ns"] + row["duration_ns"],
                attributes={
                    key: row[key]
                    for key in (
                        "tool",
                        "source",
                        "status",
                        "error_code",
                        "http_status",
                        "challenge_type",
                        "attempt",
                        "fallback",
                        "age_ms",
                    )
                    if row.get(key) is not None
                },
            )
        )
    if getattr(exporter.export(spans), "name", None) == "FAILURE":
        raise RuntimeError("span export failed")


def _export_trace(config: TraceConfig, document: dict[str, Any]) -> int:
    """Run off the event loop. Report only a failure count, never a sink error message."""
    failures = 0
    if config.directory is not None:
        try:
            _write_local(config.directory, document, config.max_traces)
        except Exception:
            failures += 1
    if config.exporter is not None:
        try:
            _send_otel(config.exporter, document)
        except Exception:
            failures += 1
    return failures


# END_BLOCK_OPTIONAL_EXPORT
