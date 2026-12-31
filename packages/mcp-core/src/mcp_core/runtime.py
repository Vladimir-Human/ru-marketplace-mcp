"""Transport selection shared by all connector entry points.

Every connector is launched the same way — ``mcp.run(...)`` — and every
connector must default to stdio, because that is the transport MCP clients
speak and the only one the existing client configs know about. Rather than
copy the env-var parsing into every ``__main__.py`` file, it lives here once.

Two rules this module exists to enforce, both protocol- or security-critical:

1. **stdio owns stdout.** A stdio MCP server's stdout *is* the JSON-RPC stream;
   one stray byte there corrupts the protocol and surfaces as a baffling
   client-side parse error. So every diagnostic here goes to stderr via
   ``log_event`` — never ``print``, never ``sys.stdout``. ``scripts/check_no_print``
   guards this, and this module is in its scan path.

2. **HTTP binds to loopback by default.** Non-loopback binds require a bearer
   token and static tenant id before the server can start. They also log an
   exposure warning: authentication does not supply TLS or isolate browser
   profiles between tenants. Each tenant needs its own process and profile.
"""
# START_MODULE_CONTRACT
# PURPOSE: Resolve and launch stdio or authenticated HTTP-family MCP servers with opt-in CORS/PNA.
# SCOPE: Transport startup/cleanup, opt-in CORS/PNA, per-tool trace context and outgoing error enrichment/redaction.
# DEPENDS: FastMCP; mcp_types protocol versions; mcp_core.http_cors/logging/errors/redact/sources/tracing; loaded handoffs; stdlib.
# LINKS: M-RUNTIME; M-HTTP-CORS; M-LOGGING; M-BROWSER-HANDOFF; M-ERRORS; M-SOURCES; M-TRACING; R-TRACING.context; R-ERROR-NEXT-STEP; R-HTTP-CORS-PNA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# STDIO_CLIENT_SCOPE: Stand in for the one stdio client on sessionless connections.
# current_client_scope: Resolve the calling client per protocol era, or None.
# browser_handoff_lifespan: Close already-loaded handoffs on server shutdown.
# TransportConfig: Hold transport, endpoint, and opt-in CORS/PNA configuration.
# BearerAuthMiddleware: Compare bearer token and optional static tenant identity.
# TraceMiddleware, install_trace_middleware: One root per call, including in-process and mounted profiles.
# ToolErrorRedactionMiddleware: Redact all ToolErrors and enrich connector errors with the next call.
# _error_source: Resolve the provider/alias or the requested tool's registry source.
# _error_pacing_floor: Read live pacer values through registry paths without importing a connector.
# install_tool_error_middleware: Install the shared boundary for serving and in-memory fixtures.
# _parse_transport: Reject unsupported transport names; blank defaults to stdio.
# _parse_port: Validate configured TCP port bounds.
# _parse_host: Trim the bind host or select loopback.
# _parse_path: Normalize the HTTP endpoint's leading slash.
# resolve_transport: Build configuration without launching or logging.
# run_server: Require exposure credentials, add auth/error/CORS middleware and dispatch FastMCP.
# _warn_if_exposed: Emit stderr warning for a non-loopback HTTP bind.
# _warn_if_cors_wildcard: Emit stderr warning when literal wildcard '*' CORS is configured.
# END_MODULE_MAP

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, LiteralString

from fastmcp.exceptions import AuthorizationError, ToolError, to_mcp_error
from fastmcp.server.dependencies import get_context, get_http_request
from fastmcp.server.middleware import Middleware
from mcp_types import CallToolRequestParams
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_core.errors import ErrorCode, error_next_step, needs_a_person
from mcp_core.http_cors import (
    ENV_HTTP_CORS as ENV_HTTP_CORS,
)
from mcp_core.http_cors import (
    ENV_HTTP_CORS_ORIGINS as ENV_HTTP_CORS_ORIGINS,
)
from mcp_core.http_cors import (
    ENV_HTTP_CORS_PNA as ENV_HTTP_CORS_PNA,
)
from mcp_core.http_cors import (
    CorsConfig,
    build_cors_middleware,
    resolve_cors_config,
)
from mcp_core.logging import log_event
from mcp_core.redact import redact_error_text
from mcp_core.sources import ALIASES, BY_NAME, SOURCES, SourceSpec
from mcp_core.tracing import current_trace, trace_call

if TYPE_CHECKING:
    from fastmcp import Context, FastMCP


# One stdio process serves exactly one client, the one holding its pipes, so on
# a sessionless connection the process stands in for that client's session.
STDIO_CLIENT_SCOPE = "stdio-process"


def current_client_scope(ctx: Context | None = None) -> str | None:
    """Identify the client a tool call belongs to, or None when nothing does.

    FastMCP 4 serves two protocol eras. A handshake-era connection (2025-11-25
    and older) has a session whose id stays the same across calls. A 2026-07-28
    connection has no session: FastMCP mints a new ``session_id`` per request,
    so it cannot tie a retry to the call that opened a challenge tab. There a
    stdio server uses the process scope; HTTP and in-memory servers get None,
    because nothing names the caller from one request to the next. CLI probes
    run outside any request and also get None.
    """
    try:
        context = ctx or get_context()
        request = context.request_context
        if request is None:
            return None
        if request.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            return context.session_id
    except RuntimeError:
        return None
    return STDIO_CLIENT_SCOPE if context.transport == "stdio" else None


@asynccontextmanager
async def browser_handoff_lifespan(server: FastMCP) -> AsyncIterator[dict]:
    """Release loaded CDP leases without requiring the optional browser extra."""
    try:
        yield {}
    finally:
        handoff = sys.modules.get("mcp_core.transport.browser_handoff")
        if handoff is not None:
            await handoff.close_handoffs()


# The transport strings FastMCP 4.x accepts for these servers. "stdio" is the
# default and the only one existing client configs rely on. "http" is the
# modern streamable-HTTP transport; "streamable-http" is its explicit alias and
# "sse" is the older Server-Sent-Events transport, both kept so operators who
# know FastMCP's own vocabulary are not surprised. Verified against the installed
# FastMCP via inspect.signature(FastMCP.run) rather than assumed.
Transport = Literal["stdio", "http", "streamable-http", "sse"]

_VALID_TRANSPORTS: tuple[Transport, ...] = ("stdio", "http", "streamable-http", "sse")
_HTTP_TRANSPORTS: frozenset[str] = frozenset({"http", "streamable-http", "sse"})

DEFAULT_TRANSPORT: Transport = "stdio"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"

ENV_TRANSPORT = "MCP_TRANSPORT"
ENV_HTTP_HOST = "MCP_HTTP_HOST"
ENV_HTTP_PORT = "MCP_HTTP_PORT"
ENV_HTTP_PATH = "MCP_HTTP_PATH"
ENV_HTTP_AUTH_TOKEN = "MCP_HTTP_AUTH_TOKEN"
ENV_HTTP_TENANT_ID = "MCP_HTTP_TENANT_ID"

# Hosts that keep the server reachable only from the machine it runs on. Any
# other value exposes it to the network and earns a warning.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


@dataclass(frozen=True)
class TransportConfig:
    """Resolved transport selection for one server launch.

    ``host``/``port``/``path``/``cors`` are only meaningful when ``transport``
    is an HTTP-family transport; for stdio they are left at their defaults and
    unused.
    """

    transport: Transport
    host: str = DEFAULT_HTTP_HOST
    port: int = DEFAULT_HTTP_PORT
    path: str = DEFAULT_HTTP_PATH
    cors: CorsConfig = field(default_factory=CorsConfig)

    @property
    def is_http(self) -> bool:
        """True when this selection runs over the network rather than stdio."""
        return self.transport in _HTTP_TRANSPORTS

    @property
    def is_loopback(self) -> bool:
        """True when the HTTP bind host is reachable only from this machine."""
        return self.host in _LOOPBACK_HOSTS


class BearerAuthMiddleware(Middleware):
    """Require one configured bearer token for HTTP requests.

    The process remains single-tenant: authenticated callers share the same
    connector and browser profile. Separate tenants require separate processes.
    """

    def __init__(self, token: str, tenant_id: str | None = None) -> None:
        self._token = token
        self._tenant_id = tenant_id

    async def __call__(self, context, call_next):
        request = get_http_request()
        supplied = request.headers.get("authorization", "")
        if not secrets.compare_digest(supplied, f"Bearer {self._token}"):
            raise self._refusal(context.message, "HTTP bearer authentication required")
        if self._tenant_id is not None:
            supplied_tenant = request.headers.get("x-mcp-tenant", "")
            if not secrets.compare_digest(supplied_tenant, self._tenant_id):
                raise self._refusal(context.message, "HTTP tenant identity mismatch")
        return await call_next(context)

    @staticmethod
    def _refusal(params: object, message: LiteralString) -> Exception:
        # FastMCP already turns a typed tools/call refusal into an isError result.
        # Elsewhere SDK 2.4 masks untyped exceptions, so translate only our fixed messages.
        error = AuthorizationError(message)
        return error if isinstance(params, CallToolRequestParams) else to_mcp_error(error)


class TraceMiddleware(Middleware):
    """Wrap dispatch, not the tool signature or result. Mounted children inherit the root."""

    async def on_call_tool(self, context, call_next):
        if context is None or current_trace() is not None:
            return await call_next(context)
        name = context.message.name
        async with trace_call(name) as root:
            result = await call_next(context)
            if name in {"compare_prices", "compare_basket", "compare_from_url"}:
                payload = getattr(result, "structured_content", None)
                if name == "compare_from_url" and isinstance(payload, dict):
                    payload = payload.get("comparison")
                if isinstance(payload, dict) and payload.get("complete") is False:
                    root.set_status("partial")
            return result


def install_trace_middleware(mcp: FastMCP, *, recovery: bool = False) -> None:
    """One middleware for correlation and redaction. Only served profiles add recovery hints."""
    installed = getattr(mcp, "middleware", None)
    if isinstance(installed, Sequence):
        for boundary in installed:
            if isinstance(boundary, ToolErrorRedactionMiddleware):
                boundary.recovery |= recovery
                return
    mcp.add_middleware(ToolErrorRedactionMiddleware(recovery=recovery))


class ToolErrorRedactionMiddleware(TraceMiddleware):
    """Redact credentials FastMCP's own error boundary leaves in a ToolError.

    FastMCP answers any non-FastMCP exception raised by a tool with
    ``ToolError(f"Error calling tool {name!r}: {e}")`` built from the raw
    exception text, and that happens outside every tool's own error handling: a
    ``ValueError`` carrying a proxy URL or a token reaches the client before any
    connector code can redact it. This is the one place that closes the hole for
    every server and every transport. Errors this project raises itself go
    through ``raise_tool_error``, which already redacts. Their existing fields
    remain unchanged, while this boundary adds the requested tool name, a pure
    next-call sentence and a missing retry delay (R-ERROR-NEXT-STEP). New strings
    are redacted too (R-SECRET-REDACTION).
    """

    def __init__(self, *, recovery: bool = True) -> None:
        super().__init__()
        self.recovery = recovery

    async def on_call_tool(self, context, call_next):
        try:
            return await super().on_call_tool(context, call_next)
        except ToolError as exc:
            text = str(exc)
            # No bound: this middleware redacts, it does not truncate. Cutting a
            # structured JSON error at redact_error_text's default 500
            # characters would hand the agent unparseable JSON, and even the
            # text's own length can cut it, because a secret shorter than
            # "<redacted>" grows the text.
            redacted = redact_error_text(text, max_len=sys.maxsize)
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                payload = None
            if (
                self.recovery
                and isinstance(payload, dict)
                and isinstance(payload.get("error"), str)
                and payload.get("error") in {code.value for code in ErrorCode}
                and isinstance(payload.get("message"), str)
                and isinstance(payload.get("retryable"), bool)
                and context is not None
            ):
                name = context.message.name
                source = _error_source(payload.get("provider"), name)
                if (
                    payload["error"] in ("rate_limited", "timeout", "transport_down")
                    and payload.get("retry_after_s") is None
                    # A block only a person can clear gets no delay of our own:
                    # a pacing floor would read as permission to retry a blocked
                    # source in two seconds.
                    and not needs_a_person(ErrorCode(payload["error"]), payload)
                ):
                    payload["retry_after_s"] = _error_pacing_floor(source)
                server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
                tool = await server.get_tool(name) if server else None
                parameters = tuple(tool.parameters.get("properties", {})) if tool else ()
                # Only a tool this server lists may be named: a standalone server
                # has neither compare_prices nor marketplace_health.
                wanted = {"compare_prices", "marketplace_health"}
                if payload["error"] == ErrorCode.AUTH_MISSING.value and payload.get("provider") == "lavka":
                    wanted.add("marketplace_sources")
                if source is not None and source.listing_tool is not None:
                    wanted.add(source.listing_tool)
                available = {item for item in wanted if server and await server.get_tool(item) is not None}
                payload["tool"] = name
                payload["next_step"] = error_next_step(
                    ErrorCode(payload["error"]),
                    name,
                    payload,
                    source=source,
                    parameters=parameters,
                    available=available,
                )
                # Keep this boundary unbounded, like the original redaction:
                # a long refusal must not lose the next_step's no-retry tail.
                redacted = redact_error_text(json.dumps(payload, ensure_ascii=False), max_len=sys.maxsize)
            if redacted == text:
                raise
            # __cause__ keeps the original ToolError for a traceback; only the
            # text the client reads changes.
            raise ToolError(redacted) from exc


# START_BLOCK_ERROR_RECOVERY


def _error_source(provider: str | None, tool: str) -> SourceSpec | None:
    """Prefer a known error provider; missing/transport providers use the tool prefix."""
    canonical = ALIASES.get(provider or "", provider or "")
    source = BY_NAME.get(canonical)
    return source or next((spec for spec in SOURCES if spec.tool_prefix and tool.startswith(spec.tool_prefix)), None)


def _error_pacing_floor(source: SourceSpec | None) -> float:
    """Read a live source pacer, never import it; profile/unknown transport floor is 3s.

    Registry paths include both WB tiers, so a retry cannot undercut a possible
    DOM fallback. Source modules are already loaded whenever their tools run;
    reading them also respects .env configuration and call-time retuning.
    """
    floors: list[float] = []
    if source is not None:
        module = sys.modules.get(source.module)
        for path in source.pacing_floor_paths:
            value = module
            for attribute in path.split("."):
                value = getattr(value, attribute, None)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                floors.append(float(value))
    return max(floors) if floors else 3.0


def install_tool_error_middleware(mcp: FastMCP) -> None:
    """Install the one shared outgoing error boundary before serving any transport."""
    install_trace_middleware(mcp, recovery=True)


# END_BLOCK_ERROR_RECOVERY


def _parse_transport(raw: str | None) -> Transport:
    """Map the ``MCP_TRANSPORT`` value to a supported transport.

    Empty or unset means stdio — the backward-compatible default. An unknown
    value is a configuration error worth failing on loudly rather than silently
    falling back, because a typo like ``MCP_TRANSPORT=htpt`` would otherwise
    start a stdio server the operator did not ask for.
    """
    if raw is None or raw.strip() == "":
        return DEFAULT_TRANSPORT

    value = raw.strip().lower()
    if value not in _VALID_TRANSPORTS:
        supported = ", ".join(_VALID_TRANSPORTS)
        raise ValueError(f"{ENV_TRANSPORT}={raw!r} is not a supported transport; use one of: {supported}")
    # mypy: membership in _VALID_TRANSPORTS narrows to the Literal at runtime,
    # but the checker cannot see that, so assert the shape it needs.
    assert value in _VALID_TRANSPORTS
    return value  # type: ignore[return-value]


def _parse_port(raw: str | None) -> int:
    """Parse ``MCP_HTTP_PORT`` into a valid TCP port.

    A non-numeric or out-of-range value is rejected rather than coerced, so a
    bad port fails at startup instead of surfacing as an obscure bind error.
    """
    if raw is None or raw.strip() == "":
        return DEFAULT_HTTP_PORT
    try:
        port = int(raw.strip())
    except ValueError:
        raise ValueError(f"{ENV_HTTP_PORT}={raw!r} is not an integer") from None
    if not (1 <= port <= 65535):
        raise ValueError(f"{ENV_HTTP_PORT}={raw!r} is out of range; must be 1-65535")
    return port


def _parse_host(raw: str | None) -> str:
    if raw is None or raw.strip() == "":
        return DEFAULT_HTTP_HOST
    return raw.strip()


def _parse_path(raw: str | None) -> str:
    """Normalise ``MCP_HTTP_PATH`` to a leading-slash endpoint path."""
    if raw is None or raw.strip() == "":
        return DEFAULT_HTTP_PATH
    path = raw.strip()
    if not path.startswith("/"):
        path = "/" + path
    return path


def resolve_transport(env: Mapping[str, str] | None = None) -> TransportConfig:
    """Resolve the transport selection from the environment.

    Pure and side-effect-free (no sockets, no logging) so it can be unit-tested
    by passing a plain dict; ``run_server`` layers logging and the actual launch
    on top. Defaults reproduce today's behaviour exactly: no env vars set means
    stdio, which is why every existing client config keeps working untouched.
    """
    source = os.environ if env is None else env

    transport = _parse_transport(source.get(ENV_TRANSPORT))
    if transport == "stdio":
        # Host/port/path/CORS are irrelevant to stdio; do not parse them, so a
        # stray MCP_HTTP_* typo cannot fail a stdio launch that never uses it.
        return TransportConfig(transport=transport)

    return TransportConfig(
        transport=transport,
        host=_parse_host(source.get(ENV_HTTP_HOST)),
        port=_parse_port(source.get(ENV_HTTP_PORT)),
        path=_parse_path(source.get(ENV_HTTP_PATH)),
        cors=resolve_cors_config(source),
    )


def _fastmcp_needs_cors_origins() -> bool:
    import fastmcp

    # None selects FastMCP's bind-dependent default; only False disables the guard.
    # Leave an explicit FastMCP allowlist in force alongside our own CORS policy.
    return (
        getattr(fastmcp.settings, "http_host_origin_protection", False) is not False
        and getattr(fastmcp.settings, "http_allowed_origins", None) is None
    )


def run_server(mcp: FastMCP, *, server_name: str, config: TransportConfig | None = None) -> int:
    """Run ``mcp`` on the transport selected by ``config`` or the environment.

    Returns a process exit code so callers can ``sys.exit(run_server(...))``.
    ``KeyboardInterrupt`` and ``BrokenPipeError`` are treated as normal
    shutdowns — a client disconnecting mid-write on stdio is expected, not an
    error worth a traceback.

    Diagnostics go to stderr only; on stdio nothing is emitted before handing
    stdout to the JSON-RPC stream.
    """
    resolved = resolve_transport() if config is None else config

    # Installed before anything can run, on every transport: this is the only
    # boundary that sees the ToolError FastMCP builds from an unexpected
    # exception, which carries the raw exception text (R-SECRET-REDACTION).
    install_tool_error_middleware(mcp)

    try:
        if resolved.is_http:
            auth_token = os.environ.get(ENV_HTTP_AUTH_TOKEN, "").strip()
            tenant_id = os.environ.get(ENV_HTTP_TENANT_ID, "").strip() or None
            if not resolved.is_loopback and not auth_token:
                raise ValueError(
                    f"{ENV_HTTP_AUTH_TOKEN} must be set when {ENV_HTTP_HOST}={resolved.host!r} is not loopback"
                )
            if not resolved.is_loopback and tenant_id is None:
                raise ValueError(
                    f"{ENV_HTTP_TENANT_ID} must be set when {ENV_HTTP_HOST}={resolved.host!r} is not loopback"
                )
            if auth_token:
                mcp.add_middleware(BearerAuthMiddleware(auth_token, tenant_id))
            _warn_if_exposed(resolved, server_name=server_name)
            _warn_if_cors_wildcard(resolved, server_name=server_name)
            log_event(
                "server_start",
                server=server_name,
                transport=resolved.transport,
                host=resolved.host,
                port=resolved.port,
                path=resolved.path,
                cors=resolved.cors.enabled,
                cors_pna=resolved.cors.pna if resolved.cors.enabled else False,
            )
            # host/port/path (and optional Starlette middleware when CORS is on)
            # flow through FastMCP.run(**transport_kwargs) into run_http_async.
            run_kwargs: dict[str, Any] = {
                "transport": resolved.transport,
                "host": resolved.host,
                "port": resolved.port,
                "path": resolved.path,
            }
            if resolved.cors.enabled:
                run_kwargs["middleware"] = [build_cors_middleware(resolved.cors)]
                if _fastmcp_needs_cors_origins():
                    run_kwargs["allowed_origins"] = list(resolved.cors.origins)
            mcp.run(**run_kwargs)
        else:
            # stdio: emit nothing here — stdout is the JSON-RPC stream and even
            # a stderr line is unnecessary noise for the common path.
            mcp.run(transport="stdio")
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # The client went away mid-write; a normal shutdown for stdio.
        return 0
    return 0


def _warn_if_exposed(config: TransportConfig, *, server_name: str) -> None:
    """Log a loud warning when an HTTP server binds beyond loopback.

    ``run_server`` has already required bearer auth and a static tenant id.
    A non-loopback bind still needs a protected network path, since the server
    does not terminate TLS or separate multiple tenants' browser profiles.
    """
    if config.is_loopback:
        return
    log_event(
        "http_bind_exposed",
        level=logging.WARNING,
        server=server_name,
        host=config.host,
        port=config.port,
        message=(
            "HTTP transport is bound beyond loopback with bearer authentication and a static tenant id. "
            "Use TLS for remote access and a separate process/browser profile per tenant."
        ),
    )


def _warn_if_cors_wildcard(config: TransportConfig, *, server_name: str) -> None:
    """Log a warning when explicit wildcard '*' CORS allows any browser origin."""
    if not (config.cors.enabled and config.cors.has_wildcard):
        return
    log_event(
        "http_cors_wildcard",
        level=logging.WARNING,
        server=server_name,
        host=config.host,
        port=config.port,
        message=(
            "HTTP CORS wildcard '*' allows any browser origin without credentials. "
            "Prefer explicit origin patterns in MCP_HTTP_CORS_ORIGINS."
        ),
    )
