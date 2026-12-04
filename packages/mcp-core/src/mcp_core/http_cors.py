"""Opt-in Streamable HTTP CORS and Chrome Private Network Access (PNA) middleware.

CORS is strictly disabled by default. When enabled, browser clients (such as
local WebUIs or explicitly allowlisted HTTPS tunnels) can connect directly to
the Streamable HTTP MCP endpoint without an external reverse-proxy shim.

Security invariants enforced here:
- Default allowlist covers loopback origins only (``http://localhost:*``,
  ``http://127.0.0.1:*``, ``http://[::1]:*``). Remote or tunnel origins must
  be allowlisted explicitly via ``MCP_HTTP_CORS_ORIGINS`` / ``--cors-origins``.
- ``Access-Control-Allow-Credentials: true`` is emitted ONLY when the request's
  ``Origin`` matches an explicit allowlist entry. For literal ``*``, the
  response emits literal ``Access-Control-Allow-Origin: *`` and NEVER sends
  ``Access-Control-Allow-Credentials: true``.
- Untrusted, malformed, ``null``, or non-HTTP(S) ``Origin`` headers are
  rejected with HTTP 403 and zero ``Access-Control-Allow-*`` headers.
- ``OPTIONS`` preflight is answered at the ASGI layer with HTTP 204 BEFORE
  ``BearerAuthMiddleware`` runs, because browsers never attach ``Authorization``
  on CORS preflight requests.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse opt-in CORS/PNA configuration, strictly match browser Origin headers, and serve ASGI CORS+PNA middleware for HTTP MCP transports.
# SCOPE: Env/config parsing, RFC 6454 origin and wildcard pattern matching, header sanitization/merging, and pure ASGI preflight/response middleware.
# DEPENDS: mcp_core.logging; stdlib dataclasses, ipaddress, logging, re, typing; starlette.middleware imported lazily when CORS is enabled.
# LINKS: M-HTTP-CORS; M-RUNTIME; M-LOGGING; R-HTTP-CORS-PNA; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_bool_env: Strictly parse a boolean environment knob (1/0, true/false, yes/no, on/off).
# parse_origin: Parse and validate an RFC 6454 HTTP(S) Origin header, rejecting null/CRLF/userinfo/paths.
# compile_origin_pattern: Compile an exact, subdomain-wildcard, port-wildcard, or literal '*' origin pattern.
# OriginDecision: Result of matching a request Origin against the configured allowlist.
# CorsConfig: Immutable CORS + PNA policy with strict origin matching and credentials guard.
# resolve_cors_config: Build CorsConfig from environment variables (disabled by default).
# CorsPnaMiddleware: Pure ASGI middleware answering OPTIONS 204 before auth and attaching CORS/PNA headers.
# build_cors_middleware: Lazily wrap CorsPnaMiddleware in Starlette Middleware for FastMCP HTTP serving.
# END_MODULE_MAP

from __future__ import annotations

import ipaddress
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mcp_core.logging import log_event

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

ENV_HTTP_CORS = "MCP_HTTP_CORS"
ENV_HTTP_CORS_ORIGINS = "MCP_HTTP_CORS_ORIGINS"
ENV_HTTP_CORS_PNA = "MCP_HTTP_CORS_PNA"

# Loopback-only default when CORS is turned on without explicit origins: local
# browser apps work immediately without opening the local MCP server (and its
# CDP browser profile) to arbitrary public origins or multi-tenant tunnels.
DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://localhost:*",
    "http://127.0.0.1:*",
    "http://[::1]:*",
)

ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
DEFAULT_ALLOW_HEADERS: tuple[str, ...] = (
    "Content-Type",
    "Accept",
    "Authorization",
    "Mcp-Session-Id",
    "MCP-Protocol-Version",
    "Last-Event-ID",
    "X-MCP-Tenant",
)
EXPOSE_HEADERS = "Mcp-Session-Id, MCP-Protocol-Version, Content-Type"
PREFLIGHT_MAX_AGE = "86400"

_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

# RFC 9110 HTTP token (safe header name characters; blocks whitespace, CRLF, delimiters).
_HEADER_TOKEN_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]{1,128}$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MAX_REQUEST_HEADERS = 32

# START_BLOCK_ORIGIN_MATCHING


def parse_bool_env(raw: str | None, *, name: str, default: bool) -> bool:
    """Parse an explicit boolean env value; reject unrecognised strings loudly."""
    if raw is None or raw.strip() == "":
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise ValueError(f"{name}={raw!r} must be a boolean (1/0, true/false, yes/no, on/off)")


def _has_unsafe_chars(text: str) -> bool:
    return any(ord(ch) < 0x21 or ord(ch) >= 0x7F for ch in text)


def _validate_host(host: str) -> str:
    """Validate and normalize an ASCII hostname, IPv4, or bracketed IPv6 literal."""
    if not host or _has_unsafe_chars(host):
        raise ValueError(f"invalid host {host!r}")
    if host.startswith("["):
        if not host.endswith("]"):
            raise ValueError(f"unterminated IPv6 host {host!r}")
        inner = host[1:-1]
        try:
            addr = ipaddress.IPv6Address(inner)
        except ValueError as exc:
            raise ValueError(f"invalid IPv6 host {host!r}") from exc
        return f"[{addr.compressed}]"

    lowered = host.lower()
    if len(lowered) > 253 or lowered.startswith(".") or lowered.endswith(".") or ".." in lowered:
        raise ValueError(f"invalid hostname {host!r}")
    labels = lowered.split(".")
    if not all(_HOST_LABEL_RE.match(label) for label in labels):
        raise ValueError(f"invalid hostname {host!r}")
    return lowered


def _split_authority(authority: str) -> tuple[str, str | None]:
    """Split ``host[:port]`` cleanly, preserving bracketed IPv6 addresses."""
    if not authority or "@" in authority or "/" in authority or "?" in authority or "#" in authority:
        raise ValueError(f"invalid authority {authority!r}")
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            raise ValueError(f"unterminated IPv6 authority {authority!r}")
        host_part = authority[: end + 1]
        rest = authority[end + 1 :]
        if not rest:
            return host_part, None
        if not rest.startswith(":"):
            raise ValueError(f"invalid IPv6 port separator in {authority!r}")
        return host_part, rest[1:]
    if ":" in authority:
        host_part, port_part = authority.split(":", 1)
        if ":" in port_part:
            raise ValueError(f"unbracketed colons in authority {authority!r}")
        return host_part, port_part
    return authority, None


def _parse_port_number(raw_port: str) -> int:
    if not raw_port.isascii() or not raw_port.isdigit():
        raise ValueError(f"invalid port {raw_port!r}")
    port = int(raw_port)
    if not (1 <= port <= 65535):
        raise ValueError(f"port {raw_port!r} out of range 1-65535")
    return port


def _default_port(scheme: str) -> int:
    return 80 if scheme == "http" else 443


@dataclass(frozen=True)
class _ParsedOrigin:
    raw: str
    scheme: str
    host: str
    port: int


@dataclass(frozen=True)
class _OriginPattern:
    raw: str
    wildcard_all: bool = False
    scheme: str = ""
    host_exact: str | None = None
    host_suffix: str | None = None
    port: int | None = None
    any_port: bool = False


# START_CONTRACT: parse_origin
# PURPOSE: Strictly parse an HTTP request Origin header per RFC 6454.
# INPUTS: Raw Origin header string from an incoming HTTP request.
# OUTPUTS: _ParsedOrigin with validated scheme/host/port, or None if invalid/null/non-HTTP(S).
# SIDE_EFFECTS: None.
def parse_origin(raw: str) -> _ParsedOrigin | None:
    """Validate an incoming HTTP ``Origin`` header; return None on any malformed value."""
    if not raw or _has_unsafe_chars(raw) or "://" not in raw:
        return None
    scheme_raw, authority = raw.split("://", 1)
    scheme = scheme_raw.lower()
    if scheme not in ("http", "https"):
        return None
    try:
        host_part, port_part = _split_authority(authority)
        host = _validate_host(host_part)
        port = _default_port(scheme) if port_part is None else _parse_port_number(port_part)
    except ValueError:
        return None
    return _ParsedOrigin(raw=raw, scheme=scheme, host=host, port=port)


# START_CONTRACT: compile_origin_pattern
# PURPOSE: Validate and compile one operator-configured CORS origin allowlist entry.
# INPUTS: Raw origin pattern string (exact origin, https://*.domain, http://host:*, or literal '*').
# OUTPUTS: Compiled _OriginPattern; raises ValueError on covert wildcards, invalid schemes, or paths.
# SIDE_EFFECTS: None.
def compile_origin_pattern(raw: str) -> _OriginPattern:
    """Compile one configured CORS origin pattern, failing loudly on invalid or overly broad syntax."""
    pattern = raw.strip()
    if not pattern or _has_unsafe_chars(pattern):
        raise ValueError(f"invalid CORS origin pattern {raw!r}")
    if pattern == "*":
        return _OriginPattern(raw="*", wildcard_all=True)

    # Allow a single trailing slash (common when copy-pasting browser URLs) but reject paths.
    cleaned = pattern[:-1] if pattern.endswith("/") and pattern.count("/") == 3 else pattern
    if "://" not in cleaned:
        raise ValueError(f"CORS origin pattern {raw!r} must include http:// or https:// (or be '*')")
    scheme_raw, authority = cleaned.split("://", 1)
    scheme = scheme_raw.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"CORS origin pattern {raw!r} must use http or https")

    host_part, port_part = _split_authority(authority)
    if port_part is None:
        any_port = False
        port: int | None = _default_port(scheme)
    elif port_part == "*":
        any_port = True
        port = None
    else:
        any_port = False
        port = _parse_port_number(port_part)

    if host_part.startswith("*."):
        suffix_raw = host_part[2:]
        if "*" in suffix_raw:
            raise ValueError(f"CORS origin pattern {raw!r} allows only a single leading '*.' wildcard")
        suffix = _validate_host(suffix_raw)
        if suffix.startswith("["):
            raise ValueError(f"CORS wildcard pattern {raw!r} cannot wrap an IPv6 literal")
        try:
            ipaddress.IPv4Address(suffix)
        except ValueError:
            pass
        else:
            raise ValueError(f"CORS wildcard pattern {raw!r} cannot wrap an IPv4 address")
        if "." not in suffix and suffix != "localhost":
            raise ValueError(
                f"CORS wildcard pattern {raw!r} is too broad; include a full domain (e.g. https://*.example.com)"
            )
        return _OriginPattern(
            raw=cleaned,
            scheme=scheme,
            host_suffix="." + suffix,
            port=port,
            any_port=any_port,
        )

    if "*" in host_part:
        raise ValueError(
            f"CORS origin pattern {raw!r} has an unsupported host wildcard; use '*.domain.tld' or literal '*'"
        )
    host = _validate_host(host_part)
    return _OriginPattern(
        raw=cleaned,
        scheme=scheme,
        host_exact=host,
        port=port,
        any_port=any_port,
    )


@dataclass(frozen=True)
class OriginDecision:
    """Result of matching a browser ``Origin`` against ``CorsConfig``."""

    allowed: bool
    allow_origin: str | None = None
    allow_credentials: bool = False


@dataclass(frozen=True)
class CorsConfig:
    """Resolved CORS and Chrome Private Network Access configuration."""

    enabled: bool = False
    origins: tuple[str, ...] = ()
    pna: bool = True
    _patterns: tuple[_OriginPattern, ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.enabled:
            if not self.origins:
                raise ValueError(f"{ENV_HTTP_CORS_ORIGINS} must contain at least one origin pattern when CORS is on")
            compiled = tuple(compile_origin_pattern(item) for item in self.origins)
            object.__setattr__(self, "_patterns", compiled)
        else:
            object.__setattr__(self, "_patterns", ())

    @property
    def has_wildcard(self) -> bool:
        """True when explicit literal ``*`` is present in the allowlist."""
        return any(p.wildcard_all for p in self._patterns)

    def match_origin(self, raw_origin: str) -> OriginDecision:
        """Evaluate an incoming ``Origin`` header against the configured allowlist.

        Explicit allowlist entries echo the validated origin with credentials
        permitted. Explicit literal ``*`` responds with literal ``*`` and NEVER
        permits credentials. Malformed or ``null`` origins are always rejected.
        """
        if not self.enabled:
            return OriginDecision(allowed=False)
        parsed = parse_origin(raw_origin)
        if parsed is None:
            return OriginDecision(allowed=False)

        for pattern in self._patterns:
            if pattern.wildcard_all:
                continue
            if parsed.scheme != pattern.scheme:
                continue
            if not pattern.any_port and parsed.port != pattern.port:
                continue
            if pattern.host_exact is not None and parsed.host == pattern.host_exact:
                return OriginDecision(allowed=True, allow_origin=parsed.raw, allow_credentials=True)
            if (
                pattern.host_suffix is not None
                and parsed.host.endswith(pattern.host_suffix)
                and len(parsed.host) > len(pattern.host_suffix)
            ):
                return OriginDecision(allowed=True, allow_origin=parsed.raw, allow_credentials=True)

        if self.has_wildcard:
            return OriginDecision(allowed=True, allow_origin="*", allow_credentials=False)

        return OriginDecision(allowed=False)


def resolve_cors_config(env: Mapping[str, str] | None = None) -> CorsConfig:
    """Resolve ``CorsConfig`` from environment variables (disabled by default)."""
    source = os.environ if env is None else env
    enabled = parse_bool_env(source.get(ENV_HTTP_CORS), name=ENV_HTTP_CORS, default=False)
    if not enabled:
        return CorsConfig(enabled=False)

    raw_origins = source.get(ENV_HTTP_CORS_ORIGINS)
    if raw_origins is None or raw_origins.strip() == "":
        origins = DEFAULT_CORS_ORIGINS
    else:
        parsed_items = tuple(item.strip() for item in raw_origins.split(",") if item.strip())
        if not parsed_items:
            raise ValueError(f"{ENV_HTTP_CORS_ORIGINS} must contain at least one origin pattern")
        origins = parsed_items

    pna = parse_bool_env(source.get(ENV_HTTP_CORS_PNA), name=ENV_HTTP_CORS_PNA, default=True)
    return CorsConfig(enabled=True, origins=origins, pna=pna)


# END_BLOCK_ORIGIN_MATCHING

# START_BLOCK_ASGI_MIDDLEWARE


def _resolve_allow_headers(requested: str | None) -> str:
    """Combine default MCP/tenant headers with validated RFC-token requested headers."""
    headers: list[str] = list(DEFAULT_ALLOW_HEADERS)
    seen = {h.lower() for h in headers}
    if requested:
        for raw_name in requested.split(",")[:_MAX_REQUEST_HEADERS]:
            name = raw_name.strip()
            if name and _HEADER_TOKEN_RE.match(name) and name.lower() not in seen:
                headers.append(name)
                seen.add(name.lower())
    return ", ".join(headers)


def _cors_response_headers(
    config: CorsConfig,
    decision: OriginDecision,
    *,
    preflight: bool,
    requested_headers: str | None = None,
) -> tuple[list[tuple[bytes, bytes]], tuple[str, ...]]:
    assert decision.allow_origin is not None
    pairs: list[tuple[bytes, bytes]] = [
        (b"access-control-allow-origin", decision.allow_origin.encode("ascii")),
        (b"access-control-expose-headers", EXPOSE_HEADERS.encode("ascii")),
    ]
    # Security invariant: never pair literal '*' with Allow-Credentials: true.
    if decision.allow_credentials and decision.allow_origin != "*":
        pairs.append((b"access-control-allow-credentials", b"true"))
    if config.pna:
        pairs.append((b"access-control-allow-private-network", b"true"))
    if preflight:
        pairs.extend(
            [
                (b"access-control-allow-methods", ALLOW_METHODS.encode("ascii")),
                (b"access-control-allow-headers", _resolve_allow_headers(requested_headers).encode("ascii")),
                (b"access-control-max-age", PREFLIGHT_MAX_AGE.encode("ascii")),
            ]
        )
        vary: tuple[str, ...] = (
            ("Origin", "Access-Control-Request-Headers", "Access-Control-Request-Private-Network")
            if config.pna
            else ("Origin", "Access-Control-Request-Headers")
        )
    else:
        vary = ("Origin",)
    return pairs, vary


def _merge_headers(
    existing: list[tuple[bytes, bytes]],
    extra: list[tuple[bytes, bytes]],
    vary_tokens: tuple[str, ...],
) -> list[tuple[bytes, bytes]]:
    """Replace any prior Access-Control-* headers and merge Vary tokens without duplicates."""
    kept: list[tuple[bytes, bytes]] = []
    vary_values: list[str] = []
    vary_seen: set[str] = set()
    for key, value in existing:
        lower = key.lower()
        if lower.startswith(b"access-control-"):
            continue
        if lower == b"vary":
            for token in value.decode("latin1").split(","):
                cleaned = token.strip()
                if cleaned and cleaned.lower() not in vary_seen:
                    vary_values.append(cleaned)
                    vary_seen.add(cleaned.lower())
            continue
        kept.append((key, value))
    for token in vary_tokens:
        if token.lower() not in vary_seen:
            vary_values.append(token)
            vary_seen.add(token.lower())
    if vary_values:
        kept.append((b"vary", ", ".join(vary_values).encode("ascii")))
    kept.extend(extra)
    return kept


def _header_value(headers: list[tuple[bytes, bytes]], target: bytes) -> str | None:
    for key, value in headers:
        if key.lower() == target:
            return value.decode("latin1")
    return None


async def _send_plain(send: Send, *, status: int, headers: list[tuple[bytes, bytes]], body: bytes = b"") -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class CorsPnaMiddleware:
    """Pure ASGI middleware enforcing opt-in CORS and Chrome PNA before MCP auth.

    Does not buffer response bodies, preserving Streamable HTTP SSE streaming.
    """

    def __init__(self, app: ASGIApp, *, config: CorsConfig) -> None:
        self.app = app
        self._config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._config.enabled:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "")).upper()
        raw_headers = list(scope.get("headers") or ())
        origin = _header_value(raw_headers, b"origin")
        req_headers = _header_value(raw_headers, b"access-control-request-headers")

        if origin is not None:
            decision = self._config.match_origin(origin)
            if not decision.allowed:
                log_event(
                    "http_cors_origin_rejected",
                    level=logging.DEBUG,
                    method=method,
                )
                await _send_plain(
                    send,
                    status=403,
                    headers=[
                        (b"content-type", b"text/plain; charset=utf-8"),
                        (b"vary", b"Origin"),
                    ],
                    body=b"Forbidden Origin",
                )
                return

            if method == "OPTIONS":
                pairs, vary = _cors_response_headers(
                    self._config,
                    decision,
                    preflight=True,
                    requested_headers=req_headers,
                )
                await _send_plain(
                    send,
                    status=204,
                    headers=_merge_headers([], pairs, vary),
                )
                return

            pairs, vary = _cors_response_headers(self._config, decision, preflight=False)
            await self.app(scope, receive, _wrap_send(send, pairs, vary))
            return

        # Requests without an Origin header (non-browser MCP clients or bare OPTIONS probes).
        if method == "OPTIONS":
            if self._config.has_wildcard:
                decision = OriginDecision(allowed=True, allow_origin="*", allow_credentials=False)
                pairs, vary = _cors_response_headers(
                    self._config,
                    decision,
                    preflight=True,
                    requested_headers=req_headers,
                )
                await _send_plain(send, status=204, headers=_merge_headers([], pairs, vary))
            else:
                await _send_plain(
                    send,
                    status=204,
                    headers=[
                        (b"allow", ALLOW_METHODS.encode("ascii")),
                        (b"vary", b"Origin"),
                    ],
                )
            return

        await self.app(scope, receive, _wrap_send(send, [], ("Origin",)))


def _wrap_send(send: Send, extra: list[tuple[bytes, bytes]], vary_tokens: tuple[str, ...]) -> Send:
    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            existing = list(message.get("headers") or ())
            updated = _merge_headers(existing, extra, vary_tokens)
            message = {**message, "headers": updated}
        await send(message)

    return wrapped


def build_cors_middleware(config: CorsConfig) -> Any:
    """Wrap ``CorsPnaMiddleware`` in Starlette's ``Middleware`` spec (imported lazily)."""
    from starlette.middleware import Middleware

    return Middleware(CorsPnaMiddleware, config=config)


# END_BLOCK_ASGI_MIDDLEWARE
