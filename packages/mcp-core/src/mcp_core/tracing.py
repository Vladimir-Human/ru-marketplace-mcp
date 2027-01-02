"""Request-scoped, payload-free timings shared by MCP tools and their adapters.

The MCP boundary owns ``async with trace_call(tool)``. Synchronous and async
helpers use ``with span("result.validate")`` inside it. ContextVar copies keep
sibling parentage independent. Counters never retain request IDs or arguments;
only sampled requests have a list of finished spans for an opted-in sink.
"""
# START_MODULE_CONTRACT
# PURPOSE: Correlate stages of one MCP invocation without capturing input, error detail or any raw output.
# SCOPE: Task-local parentage, closed label vocabularies, bounded process metrics and sampled traces.
# DEPENDS: mcp_core.errors,sources,guides,trace_export,logging; FastMCP and Pydantic error classes; loaded handoffs; stdlib.
# LINKS: M-TRACING; M-TRACE-EXPORT; M-RUNTIME; M-LOGGING; R-TRACING.context; R-TRACING.stages; R-TRACING.metrics; R-TRACING.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# TraceContext, current_trace: Expose only immutable correlation and routing labels to adapters.
# Span: Record typed results and protocol codes, never messages or arbitrary attributes.
# metrics_snapshot: Return cumulative process counts, recent percentiles and live browser gauges.
# trace_call, span: Own one root and safely close children on success, exception or cancellation.
# cache_lookup: Count a hit or miss and measure only the age of returned data.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
import secrets
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from typing import Any

from mcp_core.errors import ConnectorError, ErrorCode
from mcp_core.guides import GUIDES
from mcp_core.offer_context import observe_cache_reads
from mcp_core.sources import ALIASES, SOURCES
from mcp_core.trace_export import TraceConfig, _export_trace

__all__ = ["Span", "TraceContext", "cache_lookup", "current_trace", "metrics_snapshot", "span", "trace_call"]


# START_BLOCK_CLOSED_LABELS
# GUIDES is the static per-tool guide contract, not the name sent by the client.
# A prefix is insufficient: unknown tools can be named after arbitrary user text.
_TOOLS = frozenset(GUIDES)
_MARKETS = tuple(s for s in SOURCES if s.kind == "marketplace")
_SOURCES = frozenset(s.name for s in _MARKETS)
_STAGES = frozenset(
    {
        "request.validate",
        "request.normalize",
        "source.select",
        "source.request",
        "http",
        "response.decode",
        "cdp.attach",
        "browser.session",
        "browser.navigate",
        "browser.render",
        "extract",
        "result.normalize",
        "result.validate",
        "match",
        "card.verify",
        "basket.optimize",
        "response.build",
        "cache",
        "fallback",
    }
)
_STATUSES = frozenset(
    {"ok", "error", "timeout", "cancelled", "partial", "blocked", "unhealthy", "skipped", "hit", "miss"}
)
_ERRORS = frozenset(code.value for code in ErrorCode) | {
    "internal",
    "validation",
    "verification",
    "body_too_large",
    "http_error",
    "cancelled",
}
_FALLBACKS = _ERRORS | {"unavailable", "unsupported", "http_blocked", "cdp_unavailable"}
_CHALLENGES = frozenset({"captcha", "login", "login_or_captcha"})


def _label(value: object, allowed: frozenset[str], default: str = "unknown") -> str:
    return value if type(value) is str and value in allowed else default


def _tool_source(tool: str) -> str | None:
    # yandex_eda_ is more specific than yandex_.
    matches = [s for s in _MARKETS if s.tool_prefix and tool.startswith(s.tool_prefix)]
    return max(matches, key=lambda s: len(s.tool_prefix)).name if matches else None


@dataclass(frozen=True, slots=True)
class TraceContext:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    sampled: bool
    stage: str
    tool: str
    source: str | None


@dataclass(slots=True)
class Span:
    """Record a typed outcome when an operation returns a failure instead of raising."""

    _status: str = "ok"
    _labels: dict[str, str | int | float] = field(default_factory=dict)

    def set_status(self, status: str, *, error_code: str | None = None, challenge_type: str | None = None) -> None:
        self._status = _label(status, _STATUSES, "error")
        if error_code is None and self._status in {"error", "blocked", "unhealthy"}:
            error_code = "validation" if self._status == "unhealthy" else "internal"
        if error_code is not None:
            self._labels["error_code"] = _label(error_code, _ERRORS, "internal")
        if type(challenge_type) is str and challenge_type in _CHALLENGES:
            self._labels["challenge_type"] = challenge_type

    def http_status(self, code: int) -> None:
        if type(code) is not int or not 100 <= code <= 599:
            return
        self._labels["http_status"] = code
        if code == 429:
            self.set_status("blocked", error_code="rate_limited")
        elif code in {401, 403, 451, 498}:
            self.set_status("blocked", error_code="permission_denied")
        elif code in {408, 504}:
            self.set_status("timeout", error_code="timeout")
        elif code >= 400:
            self.set_status("error", error_code="not_found" if code == 404 else "http_error")

    def _exception(self, exc: BaseException) -> None:
        if isinstance(exc, asyncio.CancelledError):
            if self._status != "timeout":
                self.set_status("cancelled", error_code="cancelled")
            return
        if self._status not in {"ok", "partial", "hit", "miss"}:
            return
        if isinstance(exc, TimeoutError):
            self.set_status("timeout", error_code="timeout")
            return
        from fastmcp.exceptions import ToolError
        from pydantic import ValidationError

        code = "internal"
        challenge = None
        if isinstance(exc, ConnectorError) and isinstance(exc.code, ErrorCode):
            code = exc.code.value
            challenge = getattr(exc, "challenge_type", None)
        elif isinstance(exc, ToolError) and exc.args:
            # Inspect only the bounded structured error envelope. Never stringify
            # an exception, forward its text, or attach a traceback to a span.
            raw = exc.args[0]
            if type(raw) is str and len(raw) <= 64_000:
                try:
                    decoded = json.loads(raw)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, dict):
                    code = _label(decoded.get("error"), _ERRORS, "internal")
                    challenge = decoded.get("challenge_type")
        if isinstance(exc, ValidationError) or isinstance(exc.__cause__, ValidationError):
            code = "validation"
        status = "error"
        if code == "timeout":
            status = "timeout"
        elif code in {"rate_limited", "challenge_required", "permission_denied", "auth_missing"}:
            status = "blocked"
        self.set_status(status, error_code=code, challenge_type=challenge)


# END_BLOCK_CLOSED_LABELS
# START_BLOCK_METRICS
# Counts are cumulative; percentile windows are bounded independently of sampling.
_WINDOW = 1024
_LOCK = threading.Lock()


def _percentiles(window: deque[float]) -> dict[str, float | None]:
    ordered = sorted(window)
    return {f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] if ordered else None for p in (50, 95, 99)}


@dataclass(slots=True)
class _Summary:
    latency: deque[float] = field(default_factory=lambda: deque(maxlen=_WINDOW))
    statuses: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)

    def add(self, status: str, error_code: str | None, elapsed_ms: float) -> None:
        self.latency.append(elapsed_ms)
        self.statuses[status] += 1
        if error_code:
            self.errors[error_code] += 1

    def snapshot(self) -> dict[str, Any]:
        calls = self.statuses.total()
        succeeded = sum(self.statuses[k] for k in ("ok", "partial", "hit", "miss"))
        return {
            "calls": calls,
            "succeeded": succeeded,
            "failed": calls - succeeded,
            "latency_ms": _percentiles(self.latency),
            "statuses": dict(self.statuses),
            "errors": dict(self.errors),
        }


_STAGE_STATS: dict[str, _Summary] = defaultdict(_Summary)
_TOOL_STATS: dict[str, _Summary] = defaultdict(_Summary)
_SOURCE_STATS: dict[str, _Summary] = defaultdict(_Summary)
_AGES: deque[float] = deque(maxlen=_WINDOW)
_COUNTS = dict.fromkeys(
    (
        "active_browser_sessions",
        "comparisons",
        "incomplete",
        "retries",
        "fallbacks",
        "http_429",
        "cache_hits",
        "cache_misses",
        "validation_errors",
        "verification_errors",
        "export_failures",
        "blocked",
        "captcha",
        "timeouts",
    ),
    0,
)


def _observe(ctx: TraceContext, result: Span, elapsed_ms: float) -> None:
    stage, status, labels = ctx.stage, result._status, result._labels
    code = labels.get("error_code")
    error = code if isinstance(code, str) else None
    _STAGE_STATS[stage].add(status, error, elapsed_ms)
    if stage == "mcp.tool":
        _TOOL_STATS[ctx.tool].add(status, error, elapsed_ms)
        if ctx.tool in {"compare_prices", "compare_basket", "compare_from_url"} and status in {"ok", "partial"}:
            _COUNTS["comparisons"] += 1
            _COUNTS["incomplete"] += status == "partial"
    # Count store outcomes once, not again for each lower tier that saw the error.
    if ctx.source and stage in {"mcp.tool", "source.request"}:
        _SOURCE_STATS[ctx.source].add(status, error, elapsed_ms)
        _COUNTS["blocked"] += status == "blocked"
        _COUNTS["timeouts"] += status == "timeout"
        _COUNTS["captcha"] += labels.get("challenge_type") == "captcha"
    if stage == "http":
        _COUNTS["http_429"] += labels.get("http_status") == 429
        _COUNTS["retries"] += labels.get("attempt", 1) != 1
    if stage == "cache":
        _COUNTS["cache_hits"] += status == "hit"
        _COUNTS["cache_misses"] += status == "miss"
        age = labels.get("age_ms")
        if isinstance(age, (int, float)):
            _AGES.append(age)
    if status not in {"ok", "cancelled"}:
        _COUNTS["validation_errors"] += stage in {"request.validate", "result.validate"} or (
            stage == "mcp.tool" and code == "validation"
        )
        _COUNTS["verification_errors"] += stage == "card.verify"
    _COUNTS["fallbacks"] += "fallback" in labels


def metrics_snapshot() -> dict[str, Any]:
    """Cumulative process metrics; nearest-rank percentiles use the last 1024 observations per label."""
    handoff = sys.modules.get("mcp_core.transport.browser_handoff")
    retained: int | None = 0
    if handoff is not None:
        try:
            retained = int(handoff.handoff_diagnostics()["count"])
        except Exception:
            retained = None
    with _LOCK:
        cache_calls = _COUNTS["cache_hits"] + _COUNTS["cache_misses"]
        comparisons = _COUNTS["comparisons"]
        return {
            **_STAGE_STATS["mcp.tool"].snapshot(),
            **_COUNTS,
            "retained_handoffs": retained,
            "incomplete_rate": _COUNTS["incomplete"] / comparisons if comparisons else None,
            "cache_hit_rate": _COUNTS["cache_hits"] / cache_calls if cache_calls else None,
            "cache_age_ms": _percentiles(_AGES),
            "tools": {key: stats.snapshot() for key, stats in _TOOL_STATS.items()},
            "sources": {key: stats.snapshot() for key, stats in _SOURCE_STATS.items()},
            "stages": {key: stats.snapshot() for key, stats in _STAGE_STATS.items()},
        }


# END_BLOCK_METRICS
# START_BLOCK_REQUEST_CONTEXT
@dataclass(slots=True)
class _Request:
    trace_id: str
    tool: str
    sampled: bool
    max_spans: int
    wall_ns: int = field(default_factory=time.time_ns)
    origin_ns: int = field(default_factory=time.perf_counter_ns)
    records: list[dict[str, Any]] = field(default_factory=list)
    dropped: int = 0
    closed: bool = False


_ACTIVE: ContextVar[tuple[_Request, TraceContext] | None] = ContextVar("mcp_trace", default=None)


def current_trace() -> TraceContext | None:
    """A task copied into a retained browser handoff must not leak a finished request."""
    active = _ACTIVE.get()
    return active[1] if active is not None and not active[0].closed else None


@contextmanager
def _measure(request: _Request, parent: TraceContext | None, stage: str, source: str | None) -> Iterator[Span]:
    ctx = TraceContext(
        request.trace_id,
        f"{secrets.randbelow(2**64 - 1) + 1:016x}",
        parent.span_id if parent else None,
        request.sampled,
        stage,
        request.tool,
        source,
    )
    result = Span()
    row: dict[str, Any] | None = None
    with _LOCK:
        started = time.perf_counter_ns()
        if stage == "browser.session":
            _COUNTS["active_browser_sessions"] += 1
        if request.sampled and not request.closed:
            # Reserve in start order. A limit can evict a child, never its parent.
            if len(request.records) < request.max_spans:
                row = {
                    "trace_id": ctx.trace_id,
                    "span_id": ctx.span_id,
                    "parent_span_id": ctx.parent_span_id,
                    "tool": ctx.tool,
                    "stage": stage,
                    "source": source,
                    "start_ns": request.wall_ns + started - request.origin_ns,
                }
                request.records.append(row)
            else:
                request.dropped += 1
    token = _ACTIVE.set((request, ctx))
    try:
        yield result
    except BaseException as exc:
        result._exception(exc)
        raise
    finally:
        _ACTIVE.reset(token)
        duration_ns = time.perf_counter_ns() - started
        with _LOCK:
            if stage == "browser.session":
                _COUNTS["active_browser_sessions"] -= 1
            if not request.closed:
                _observe(ctx, result, duration_ns / 1_000_000)
                if row is not None:
                    row.update(status=result._status, duration_ns=duration_ns, **result._labels)
                if parent is None:
                    request.closed = True
                    # A deliberately retained browser task can outlive the tool.
                    # Freeze that partial interval; never label it a success.
                    end_ns = request.wall_ns + started - request.origin_ns + duration_ns
                    for record in request.records:
                        if "status" not in record:
                            elapsed = end_ns - record["start_ns"]
                            record.update(status="detached", duration_ns=max(0, elapsed))


@asynccontextmanager
async def trace_call(tool: str) -> AsyncIterator[Span]:
    """Own one invocation. Flush only at the root, after resetting the task-local context."""
    config = TraceConfig.resolve()
    trace_id = f"{secrets.randbelow(2**128 - 1) + 1:032x}"
    request = _Request(trace_id, _label(tool, _TOOLS), config.samples(trace_id), config.max_spans)
    try:
        with (
            observe_cache_reads(lambda hit, elapsed: cache_lookup(hit, age_s=elapsed)),
            _measure(request, None, "mcp.tool", _tool_source(request.tool)) as root,
        ):
            yield root
    finally:
        if request.sampled:
            from mcp_core.logging import log_event

            document = {"trace_id": trace_id, "dropped_spans": request.dropped, "spans": request.records}
            request.records = []
            try:
                # A fresh Context also prevents baggage and request context from
                # being inherited by an explicitly supplied external exporter.
                failures = await asyncio.to_thread(Context().run, _export_trace, config, document)
                log_event("trace.complete", trace_id=trace_id, tool=request.tool, export_failures=failures)
            except Exception:
                failures = 1
            with _LOCK:
                _COUNTS["export_failures"] += failures


@contextmanager
def span(
    stage: str,
    *,
    source: str | None = None,
    attempt: int | None = None,
    fallback: str | None = None,
) -> Iterator[Span]:
    """Time a named stage. Outside an invocation no root, telemetry or I/O is created."""
    active = _ACTIVE.get()
    if active is None or active[0].closed:
        yield Span()
        return
    request, parent = active
    candidate = ALIASES.get(source, source) if type(source) is str else None
    market = candidate if candidate in _SOURCES else parent.source
    with _measure(request, parent, _label(stage, _STAGES), market) as child:
        if type(attempt) is int and 1 <= attempt <= 1000:
            child._labels["attempt"] = attempt
        if fallback is not None:
            child._labels["fallback"] = _label(fallback, _FALLBACKS)
        yield child


def cache_lookup(hit: bool, *, age_s: float | None = None) -> None:
    """Record only the counted cache outcome and hit age, never a cache key or value."""
    with span("cache") as lookup:
        lookup.set_status("hit" if hit else "miss")
        if hit and age_s is not None and type(age_s) in (int, float) and 0 <= age_s <= 365 * 86400:
            lookup._labels["age_ms"] = round(age_s * 1000, 3)


# END_BLOCK_REQUEST_CONTEXT
