"""Shared server-flag parsing for MCP server console scripts.

Keeps HTTP/CORS CLI flag handling out of ``marketplace_connector/cli.py`` (which
sits near its line cap) and shares the exact same flags across ``marketplace-mcp
serve``, ``marketplace-mcp <server-flags>``, ``compare-mcp``, and ``decision-mcp``.

Zero-argument invocations stay untouched stdio launches. This module never writes
to ``sys.stdout`` directly so ``scripts/check_no_print.py`` remains clean.
"""
# START_MODULE_CONTRACT
# PURPOSE: Parse server transport and CORS/PNA CLI flags into a validated TransportConfig and dispatch run_server.
# SCOPE: Pure argv/env parsing, server-flag recognition, help formatting, and CLI runner wrapper with stderr errors.
# DEPENDS: mcp_core.http_cors; mcp_core.runtime; stdlib collections.abc, dataclasses, os, sys, typing.
# LINKS: M-RUNTIME-CLI; M-RUNTIME; M-HTTP-CORS; M-MARKETPLACE; M-COMPARE; R-HTTP-CORS-PNA; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SERVER_FLAGS: Set of long option names accepted by MCP server entrypoints.
# is_server_flag: Check whether an argv token begins with a recognised server flag.
# ServerCliResult: Pure parse outcome holding TransportConfig, help_text, or error/exit_code.
# format_server_help: Build concise usage text for server transport and CORS/PNA flags.
# parse_server_args: Parse server CLI flags overlaid onto environment defaults without side effects.
# run_server_cli: Parse argv, emit help/errors, lazily load the FastMCP instance, and launch run_server.
# END_MODULE_MAP

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, TextIO

from mcp_core.http_cors import (
    DEFAULT_CORS_ORIGINS,
    ENV_HTTP_CORS,
    ENV_HTTP_CORS_ORIGINS,
    ENV_HTTP_CORS_PNA,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from mcp_core.runtime import TransportConfig

# Mirrored from mcp_core.runtime so `--help` and flag checks never pay for FastMCP import.
ENV_TRANSPORT = "MCP_TRANSPORT"
ENV_HTTP_HOST = "MCP_HTTP_HOST"
ENV_HTTP_PORT = "MCP_HTTP_PORT"
ENV_HTTP_PATH = "MCP_HTTP_PATH"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"

SERVER_FLAGS: frozenset[str] = frozenset(
    {
        "--transport",
        "--host",
        "--port",
        "--path",
        "--cors",
        "--cors-origins",
        "--no-pna",
    }
)

_VALUE_FLAGS: frozenset[str] = frozenset({"--transport", "--host", "--port", "--path", "--cors-origins"})

# START_BLOCK_SERVER_CLI


def is_server_flag(arg: str) -> bool:
    """Return True when ``arg`` is a recognised server flag (``--flag`` or ``--flag=value``)."""
    name = arg.split("=", 1)[0]
    return name in SERVER_FLAGS


@dataclass(frozen=True)
class ServerCliResult:
    """Outcome of pure server CLI flag parsing."""

    config: TransportConfig | None = None
    help_text: str | None = None
    error: str | None = None
    exit_code: int = 0


def format_server_help(prog: str, *, default_http: bool = False) -> str:
    """Return a concise usage screen for server transport and CORS/PNA flags."""
    default_mode = "http" if default_http else "stdio (or http when HTTP/CORS flags are given)"
    default_origins = ", ".join(DEFAULT_CORS_ORIGINS)
    return (
        f"Usage: {prog} [options]\n"
        "\n"
        f"Start the MCP server (default transport: {default_mode}).\n"
        "\n"
        "Options:\n"
        "  --transport <mode>       stdio, http, streamable-http, or sse (env: MCP_TRANSPORT)\n"
        f"  --host <host>            HTTP bind host (default: {DEFAULT_HTTP_HOST}; env: MCP_HTTP_HOST)\n"
        f"  --port <port>            HTTP bind port (default: {DEFAULT_HTTP_PORT}; env: MCP_HTTP_PORT)\n"
        f"  --path <path>            HTTP endpoint path (default: {DEFAULT_HTTP_PATH}; env: MCP_HTTP_PATH)\n"
        "  --cors                   enable opt-in browser CORS + Chrome PNA (env: MCP_HTTP_CORS=1)\n"
        f"  --cors-origins <list>    comma-separated allowed origins (implies --cors; default: {default_origins})\n"
        "  --no-pna                 omit Access-Control-Allow-Private-Network (env: MCP_HTTP_CORS_PNA=0)\n"
        "  -h, --help               show this help text and exit\n"
        "\n"
        "Security:\n"
        "  Non-loopback binds still require MCP_HTTP_AUTH_TOKEN and MCP_HTTP_TENANT_ID.\n"
        "  Remote browser clients (e.g. https://*.trycloudflare.com) must be allowlisted explicitly."
    )


def _next_value(flag: str, inline: str | None, items: list[str], index: int) -> tuple[str | None, int, str | None]:
    if inline is not None:
        if inline == "":
            return None, index, f"{flag} requires a non-empty value"
        return inline, index, None
    if index + 1 >= len(items):
        return None, index, f"{flag} requires a value"
    value = items[index + 1]
    if value == "" or (flag != "--path" and value.startswith("-")):
        return None, index, f"{flag} requires a value"
    return value, index + 1, None


# START_CONTRACT: parse_server_args
# PURPOSE: Parse server CLI flags and merge them over environment defaults into one TransportConfig.
# INPUTS: argv sequence, optional env mapping, program name for help, and default_http switch (True for `serve`).
# OUTPUTS: ServerCliResult with validated TransportConfig, help_text (exit 0), or error (exit 2).
# SIDE_EFFECTS: None.
def parse_server_args(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    prog: str = "marketplace-mcp serve",
    default_http: bool = False,
) -> ServerCliResult:
    """Parse server transport and CORS/PNA CLI flags without mutating ``os.environ``."""
    items = list(argv)
    transport: str | None = None
    host: str | None = None
    port: str | None = None
    path: str | None = None
    cors = False
    cors_origins: str | None = None
    no_pna = False

    idx = 0
    while idx < len(items):
        token = items[idx]
        if token in ("-h", "--help"):
            return ServerCliResult(help_text=format_server_help(prog, default_http=default_http), exit_code=0)

        flag, sep, inline_val = token.partition("=")
        inline = inline_val if sep else None

        if flag in _VALUE_FLAGS:
            val, idx, err = _next_value(flag, inline, items, idx)
            if err is not None:
                return ServerCliResult(error=err, exit_code=2)
            assert val is not None
            if flag == "--transport":
                transport = val
            elif flag == "--host":
                host = val
            elif flag == "--port":
                port = val
            elif flag == "--path":
                path = val
            elif flag == "--cors-origins":
                cors_origins = val
                cors = True
        elif flag == "--cors":
            if inline is not None:
                return ServerCliResult(error="--cors takes no value", exit_code=2)
            cors = True
        elif flag == "--no-pna":
            if inline is not None:
                return ServerCliResult(error="--no-pna takes no value", exit_code=2)
            no_pna = True
        elif token.startswith("-"):
            return ServerCliResult(
                error=f"unknown server option {token!r}; run `{prog} --help` for supported flags",
                exit_code=2,
            )
        else:
            return ServerCliResult(
                error=f"unexpected argument {token!r}; run `{prog} --help` for usage",
                exit_code=2,
            )
        idx += 1

    has_http_flags = any(x is not None for x in (host, port, path, cors_origins)) or cors or no_pna
    if transport is not None and transport.strip().lower() == "stdio" and has_http_flags:
        return ServerCliResult(
            error="HTTP/CORS flags (--host, --port, --path, --cors, --cors-origins, --no-pna) require an HTTP transport",
            exit_code=2,
        )

    merged = dict(os.environ if env is None else env)
    if transport is not None:
        merged[ENV_TRANSPORT] = transport
    else:
        env_transport = merged.get(ENV_TRANSPORT, "").strip().lower()
        if not env_transport:
            if default_http or has_http_flags:
                merged[ENV_TRANSPORT] = "http"
        elif env_transport == "stdio" and has_http_flags:
            merged[ENV_TRANSPORT] = "http"

    if host is not None:
        merged[ENV_HTTP_HOST] = host
    if port is not None:
        merged[ENV_HTTP_PORT] = port
    if path is not None:
        merged[ENV_HTTP_PATH] = path
    if cors:
        merged[ENV_HTTP_CORS] = "1"
    if cors_origins is not None:
        merged[ENV_HTTP_CORS_ORIGINS] = cors_origins
    if no_pna:
        merged[ENV_HTTP_CORS_PNA] = "0"

    from mcp_core import runtime

    try:
        config = runtime.resolve_transport(merged)
    except ValueError as exc:
        return ServerCliResult(error=str(exc), exit_code=2)
    return ServerCliResult(config=config, exit_code=0)


def run_server_cli(
    load_mcp: Callable[[], FastMCP],
    *,
    server_name: str,
    argv: Sequence[str],
    prog: str,
    default_http: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Parse CLI server flags, load the FastMCP server lazily, and launch ``run_server``."""
    out_stream = sys.stderr if out is None else out
    err_stream = sys.stderr if err is None else err
    parsed = parse_server_args(argv, prog=prog, default_http=default_http)
    if parsed.help_text is not None:
        out_stream.write(parsed.help_text + "\n")
        return 0
    if parsed.error is not None or parsed.config is None:
        err_stream.write(f"{parsed.error}\n")
        return parsed.exit_code or 2

    from mcp_core import runtime

    try:
        return runtime.run_server(load_mcp(), server_name=server_name, config=parsed.config)
    except ValueError as exc:
        err_stream.write(f"{exc}\n")
        return 2


# END_BLOCK_SERVER_CLI
