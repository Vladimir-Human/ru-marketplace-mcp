"""Shared runtime for ru-marketplace-mcp connectors.

Every marketplace connector in this repo is a thin FastMCP wrapper over the
primitives collected here, so that adding a new source means writing fetch +
parse logic and nothing else:

- ``errors``      — provider-agnostic error taxonomy mapped onto MCP ToolError.
- ``http``        — httpx timeout/retry helpers and HTTP-status classification.
- ``logging``     — stderr JSON logger (stdout is reserved for JSON-RPC).
- ``redact``      — strips PII/session material out of error text.
- ``resilience``  — tolerant-reader parsing plus structural drift detection.
- ``cache``       — in-process TTL cache for idempotent upstream reads.
- ``transport``   — anonymous HTTP tier and authenticated Chrome-CDP tier.

Never write to stdout from a stdio MCP server: it corrupts the JSON-RPC stream.
Use ``log_event`` (stderr) or the FastMCP ``Context`` logging methods.
"""
# START_MODULE_CONTRACT
# PURPOSE: Publish shared connector runtime primitives and package version lazily via PEP 562.
# SCOPE: Public error, HTTP, logging and redaction exports without eager fastmcp/httpx imports; no server launch.
# DEPENDS: mcp_core.errors,http,logging,redact loaded on attribute access; stdlib typing.
# LINKS: M-CORE; M-ERRORS; M-HTTP; M-LOGGING; M-REDACT; R-OLD-BUILD-INFO.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# __all__: Declare the shared package facade for connector imports.
# __getattr__: Lazily resolve and cache public facade exports without eager heavy imports.
# __dir__: Expose lazy facade exports alongside module globals for introspection.
# __version__ / __release_date__: Identify the shared runtime release and its date.
# END_MODULE_MAP

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp_core.errors import (
        AuthMissingError,
        BadRequestError,
        ConnectorError,
        ErrorCode,
        NotFoundError,
        ParserDriftError,
        PermissionDeniedError,
        RateLimitedError,
        TransportDownError,
        UpstreamTimeoutError,
        raise_tool_error,
    )
    from mcp_core.http import classify_http_error, get_timeout, parse_retry_after
    from mcp_core.logging import log_event
    from mcp_core.redact import redact_error_text

__all__ = [
    "AuthMissingError",
    "BadRequestError",
    "ConnectorError",
    "ErrorCode",
    "NotFoundError",
    "ParserDriftError",
    "PermissionDeniedError",
    "RateLimitedError",
    "TransportDownError",
    "UpstreamTimeoutError",
    "classify_http_error",
    "get_timeout",
    "log_event",
    "parse_retry_after",
    "raise_tool_error",
    "redact_error_text",
]

# START_BLOCK_RELEASE_METADATA
__version__ = "2.12.0"
__release_date__ = "2026-12-02"
# END_BLOCK_RELEASE_METADATA

_ERRORS_EXPORTS = frozenset(
    {
        "AuthMissingError",
        "BadRequestError",
        "ConnectorError",
        "ErrorCode",
        "NotFoundError",
        "ParserDriftError",
        "PermissionDeniedError",
        "RateLimitedError",
        "TransportDownError",
        "UpstreamTimeoutError",
        "raise_tool_error",
    }
)
_HTTP_EXPORTS = frozenset({"classify_http_error", "get_timeout", "parse_retry_after"})
_LOGGING_EXPORTS = frozenset({"log_event"})
_REDACT_EXPORTS = frozenset({"redact_error_text"})


def __getattr__(name: str) -> Any:
    if name in _ERRORS_EXPORTS:
        from mcp_core import errors

        value = getattr(errors, name)
    elif name in _HTTP_EXPORTS:
        from mcp_core import http

        value = getattr(http, name)
    elif name in _LOGGING_EXPORTS:
        from mcp_core import logging

        value = getattr(logging, name)
    elif name in _REDACT_EXPORTS:
        from mcp_core import redact

        value = getattr(redact, name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
