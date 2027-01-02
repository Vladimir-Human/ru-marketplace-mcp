"""Pure one-command MCP client configuration generator for ru-marketplace-mcp.

Generates copy-pasteable, schema-validated JSON, TOML, CLI, and HTTP launch
snippets for every supported MCP host without ever reading live secrets from
``os.environ`` or writing to disk.
"""

# START_MODULE_CONTRACT
# PURPOSE: Render schema-valid MCP client configuration snippets for 9 supported hosts without reading live secrets.
# SCOPE: Pure config generation (JSON, TOML, CLI add, HTTP serve), runner/source/port validation, and explicit secret placeholders.
# DEPENDS: mcp_core.sources; stdlib collections.abc, dataclasses, json, re, typing.
# LINKS: M-CLIENT-CONFIG; M-SOURCES; R-CLI-CLIENT-CONFIG.schemas; R-CLI-CLIENT-CONFIG.no-live-secrets; R-CLI-CLIENT-CONFIG.validation.
# KEYWORDS: HTTP server hint, source filter, loopback, tenant, CDP port.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SUPPORTED_CLIENTS: Canonical ordered tuple of the 9 supported MCP host targets.
# SUPPORTED_RUNNERS: Canonical launch runners (uvx, uv, pip, docker).
# RenderedConfig: Immutable typed result holding client, format, target path hint, content and notes.
# list_supported_clients: Return SUPPORTED_CLIENTS for CLI discovery and help screens.
# _http_launch_notes: Keep runner, source selection and port settings on the server, never in HTTP client entries.
# render_client_config: Validate options and render a schema-valid snippet for the requested MCP client.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mcp_core import sources as _sources

ConfigFormat = Literal["json", "toml", "cli", "shell"]

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude-desktop",
    "claude-code",
    "cursor",
    "antigravity",
    "vscode",
    "windsurf",
    "codex",
    "gemini-cli",
    "http",
)
SUPPORTED_RUNNERS: tuple[str, ...] = ("uvx", "uv", "pip", "docker")

_CLIENT_ALIASES: dict[str, str] = {"claude": "claude-desktop", "gemini": "gemini-cli"}
_PROFILE_SCRIPTS: dict[str, str] = {"full": "marketplace-mcp", "compare": "compare-mcp", "decision": "decision-mcp"}
_DEFAULT_HTTP_PORT = 8000
_PACKAGE_NAME = "ru-marketplace-mcp"
_DOCKER_IMAGE = "ghcr.io/vladimir-human/ru-marketplace-mcp:latest"

# Strictly static, obvious placeholders. This module NEVER imports os or reads os.environ.
_OFFICIAL_API_PLACEHOLDERS: tuple[tuple[str, str], ...] = (
    ("WB_API_KEY", "<YOUR_WB_API_TOKEN>"),
    ("OZON_CLIENT_ID", "<YOUR_OZON_CLIENT_ID>"),
    ("OZON_API_KEY", "<YOUR_OZON_API_KEY>"),
    ("YANDEX_MARKET_API_KEY", "<YOUR_YANDEX_MARKET_API_KEY>"),
    ("AVITO_CLIENT_ID", "<YOUR_AVITO_CLIENT_ID>"),
    ("AVITO_CLIENT_SECRET", "<YOUR_AVITO_CLIENT_SECRET>"),
)
_PRICE_HISTORY_PLACEHOLDERS: tuple[tuple[str, str], ...] = (
    ("MCP_PRICE_HISTORY", "1"),
    ("MCP_PRICE_HISTORY_DB", "<PATH_TO_PRICE_HISTORY_SQLITE_DB>"),
)
_BEARER_PLACEHOLDER = "<YOUR_MCP_HTTP_AUTH_TOKEN>"
_TENANT_PLACEHOLDER = "<YOUR_MCP_HTTP_TENANT_ID>"

_TARGET_PATH_HINTS: dict[str, str] = {
    "claude-desktop": (
        "macOS: ~/Library/Application Support/Claude/claude_desktop_config.json | "
        "Windows: %APPDATA%\\Claude\\claude_desktop_config.json | "
        "Linux: ~/.config/Claude/claude_desktop_config.json"
    ),
    "claude-code": "Run in terminal (stores server in ~/.claude.json user scope)",
    "cursor": "~/.cursor/mcp.json (or project .cursor/mcp.json)",
    "antigravity": "~/.gemini/config/mcp_config.json",
    "vscode": ".vscode/mcp.json (workspace) or User mcp.json",
    "windsurf": "~/.codeium/windsurf/mcp_config.json",
    "codex": "~/.codex/config.toml",
    "gemini-cli": "~/.gemini/settings.json",
    "http": "Run in terminal; connect remote/browser MCP client to http://127.0.0.1:<port>/mcp",
}
_FALLBACK_CATEGORY_PRESETS: frozenset[str] = frozenset(
    {
        "aggregator",
        "beauty",
        "books",
        "classifieds",
        "cross_border",
        "digital",
        "diy",
        "electronics",
        "fashion",
        "general",
        "grocery",
        "hardware",
        "kids",
        "pharmacy",
        "real_estate",
    }
)
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_CATEGORY_TOKEN_RE = re.compile(r"^@[a-z][a-z0-9_]{0,31}$")
_SOURCE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")

__all__ = [
    "SUPPORTED_CLIENTS",
    "SUPPORTED_RUNNERS",
    "ConfigFormat",
    "RenderedConfig",
    "list_supported_clients",
    "render_client_config",
]


@dataclass(frozen=True)
class RenderedConfig:
    """Generated configuration payload and operator guidance for one MCP client."""

    client: str
    format: ConfigFormat
    target_path_hint: str
    content: str
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain JSON-safe dictionary."""
        return {
            "client": self.client,
            "format": self.format,
            "target_path_hint": self.target_path_hint,
            "content": self.content,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class _RenderSpec:
    server_name: str
    runner: str
    script: str
    env: Mapping[str, str]
    http_port: int | None
    cors: bool


def list_supported_clients() -> tuple[str, ...]:
    """Return the canonical tuple of supported client targets."""
    return SUPPORTED_CLIENTS


# START_BLOCK_VALIDATION


def _normalize_choice(
    raw: str,
    *,
    kind: str,
    allowed: Sequence[str],
    aliases: Mapping[str, str] = (),  # type: ignore[assignment]
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"unsupported {kind} {raw!r}; choose one of: {', '.join(allowed)}")
    key = raw.strip().lower()
    canonical = aliases.get(key, key) if aliases else key
    if canonical not in allowed:
        raise ValueError(f"unsupported {kind} {raw!r}; choose one of: {', '.join(allowed)}")
    return canonical


def _validate_port(value: int | None, *, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 65535):
        raise ValueError(f"{name} must be an integer between 1 and 65535; got {value!r}")
    return value


def _validate_server_name(server_name: str) -> str:
    if not isinstance(server_name, str) or not _SERVER_NAME_RE.match(server_name):
        raise ValueError(f"invalid server_name {server_name!r}; use 1-64 ASCII letters, digits, '-' or '_'")
    return server_name


def _known_categories() -> frozenset[str]:
    dynamic = getattr(_sources, "KNOWN_CATEGORIES", None)
    if dynamic:
        return _FALLBACK_CATEGORY_PRESETS | frozenset(str(c).lower() for c in dynamic)
    return _FALLBACK_CATEGORY_PRESETS


def _normalize_sources(sources: Sequence[str] | str | None) -> str | None:
    if sources is None:
        return None
    raw_items = sources.split(",") if isinstance(sources, str) else list(sources)
    categories = _known_categories()
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, str):
            raise ValueError(f"source entry must be a string; got {type(raw).__name__}")
        token = raw.strip().lower()
        if not token:
            continue
        if token.startswith("@"):
            normalized_cat = "@" + token[1:].replace("-", "_")
            if not _CATEGORY_TOKEN_RE.match(normalized_cat) or normalized_cat[1:] not in categories:
                raise ValueError(f"unknown source category preset {raw!r}")
            resolved = normalized_cat
        else:
            if not _SOURCE_TOKEN_RE.match(token):
                raise ValueError(f"invalid source name {raw!r}")
            candidate = token.replace("-", "_")
            resolved = _sources.ALIASES.get(token, _sources.ALIASES.get(candidate, candidate))
            if resolved not in _sources.MOUNTABLE:
                supported = ", ".join(sorted(_sources.MOUNTABLE))
                raise ValueError(f"unknown source {raw!r}; supported: {supported}")
        if resolved not in seen:
            seen.add(resolved)
            normalized.append(resolved)
    if not normalized:
        raise ValueError("sources selection is empty")
    return ",".join(normalized)


def _build_env(
    *,
    sources_csv: str | None,
    cdp_port: int | None,
    include_official_api_placeholders: bool,
    include_price_history_placeholder: bool,
) -> dict[str, str]:
    env: dict[str, str] = {}
    if sources_csv is not None:
        env["MARKETPLACE_SOURCES"] = sources_csv
    if cdp_port is not None:
        env["CHROME_CDP_PORT"] = str(cdp_port)
    if include_official_api_placeholders:
        env.update(_OFFICIAL_API_PLACEHOLDERS)
    if include_price_history_placeholder:
        env.update(_PRICE_HISTORY_PLACEHOLDERS)
    return env


def _runner_command(spec: _RenderSpec) -> tuple[str, list[str]]:
    if spec.runner == "uvx":
        return "uvx", ["--from", _PACKAGE_NAME, spec.script]
    if spec.runner == "uv":
        return "uv", ["run", spec.script]
    if spec.runner == "pip":
        return spec.script, []
    args = [
        "run",
        "-i",
        "--rm",
        *(a for k, v in spec.env.items() for a in ("-e", f"{k}={v}")),
        _DOCKER_IMAGE,
        spec.script,
    ]
    return "docker", args


# END_BLOCK_VALIDATION

# START_BLOCK_RENDERERS


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    out = "".join(f"\\u{ord(ch):04x}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in escaped)
    return f'"{out}"'


def _shell_quote(token: str) -> str:
    if not token:
        return '""'
    if any(ch.isspace() or ch in "\"'()&;$`|<>\\{}[]" for ch in token):
        return '"' + token.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return token


def _http_endpoint(port: int) -> str:
    return f"http://127.0.0.1:{port}/mcp"


def _http_serve_args(script: str, port: int, *, cors: bool, docker: bool = False) -> list[str]:
    base = ["serve"] if script == "marketplace-mcp" else ["--transport", "http"]
    flags = [*base, *(["--host", "0.0.0.0"] if docker else []), "--port", str(port)]
    if cors:
        flags.append("--cors")
    return flags


def _http_launch_notes(spec: _RenderSpec) -> list[str]:
    # The server owns the filter. Give the same launch instructions as --client http.
    server = _render_http_snippet(spec)
    return ["Start the HTTP server first (replace the placeholders):", *server.content.splitlines()]


def _placeholder_notes(env: Mapping[str, str]) -> list[str]:
    notes: list[str] = []
    if any(k in env for k, _ in _OFFICIAL_API_PLACEHOLDERS):
        pairs = ", ".join(f"{k}={v}" for k, v in _OFFICIAL_API_PLACEHOLDERS)
        notes.append(f"Official API placeholders (never auto-filled from env): {pairs}.")
    if "MCP_PRICE_HISTORY_DB" in env:
        notes.append(
            "Opt-in local SQLite price history placeholders: "
            "MCP_PRICE_HISTORY=1, MCP_PRICE_HISTORY_DB=<PATH_TO_PRICE_HISTORY_SQLITE_DB>."
        )
    return notes


def _render_json_client(client: str, spec: _RenderSpec) -> RenderedConfig:
    root_key = "servers" if client == "vscode" else "mcpServers"
    notes: list[str] = []
    if spec.http_port is not None:
        entry: dict[str, Any] = {
            "url": _http_endpoint(spec.http_port),
            "headers": {"Authorization": f"Bearer {_BEARER_PLACEHOLDER}"},
        }
        if client == "vscode":
            entry = {"type": "http", **entry}
        notes.extend(_http_launch_notes(spec))
        notes.append(f"Replace {_BEARER_PLACEHOLDER} with the token passed in MCP_HTTP_AUTH_TOKEN.")
        notes.extend(_placeholder_notes(spec.env))
    else:
        cmd, args = _runner_command(spec)
        entry = {"command": cmd, "args": args}
        if client == "vscode":
            entry = {"type": "stdio", **entry}
        if spec.env and spec.runner != "docker":
            entry["env"] = dict(spec.env)
        notes.append(f"Merge under the top-level `{root_key}` object and restart {client}.")
        if spec.cors:
            notes.append("Note: cors=True applies only to HTTP mode (pass http_port or use client='http').")
        if spec.env:
            notes.append("All placeholder values use explicit <...> markers; replace only the ones you opt into.")
    payload = json.dumps({root_key: {spec.server_name: entry}}, indent=2, ensure_ascii=False)
    return RenderedConfig(client, "json", _TARGET_PATH_HINTS[client], payload, tuple(notes))


def _render_codex_toml(spec: _RenderSpec) -> RenderedConfig:
    lines: list[str] = [f"[mcp_servers.{spec.server_name}]"]
    notes: list[str] = []
    if spec.http_port is not None:
        lines.append(f"url = {_toml_string(_http_endpoint(spec.http_port))}")
        lines.append('bearer_token_env_var = "MCP_HTTP_AUTH_TOKEN"')
        notes.extend(_http_launch_notes(spec))
        notes.append(f"Export MCP_HTTP_AUTH_TOKEN={_BEARER_PLACEHOLDER} in your shell before launching Codex.")
        notes.extend(_placeholder_notes(spec.env))
    else:
        cmd, args = _runner_command(spec)
        lines.append(f"command = {_toml_string(cmd)}")
        lines.append(f"args = [{', '.join(_toml_string(a) for a in args)}]")
        if spec.env and spec.runner != "docker":
            lines.extend(["", f"[mcp_servers.{spec.server_name}.env]"])
            lines.extend(f"{k} = {_toml_string(v)}" for k, v in spec.env.items())
        notes.append("Append this table to ~/.codex/config.toml and restart Codex.")
    return RenderedConfig("codex", "toml", _TARGET_PATH_HINTS["codex"], "\n".join(lines), tuple(notes))


def _render_claude_code(spec: _RenderSpec) -> RenderedConfig:
    notes: list[str] = []
    if spec.http_port is not None:
        parts = [
            "claude",
            "mcp",
            "add",
            "--transport",
            "http",
            spec.server_name,
            _http_endpoint(spec.http_port),
            "--header",
            f"Authorization: Bearer {_BEARER_PLACEHOLDER}",
        ]
        notes.extend(_http_launch_notes(spec))
        notes.extend(_placeholder_notes(spec.env))
    else:
        cmd, args = _runner_command(spec)
        parts = ["claude", "mcp", "add", spec.server_name, "--scope", "user"]
        if spec.runner != "docker":
            parts.extend(a for k, v in spec.env.items() for a in ("-e", f"{k}={v}"))
        parts.extend(["--", cmd, *args])
        notes.append("Run once in your terminal; use `--scope project` instead of `user` for a repo-local entry.")
    return RenderedConfig(
        "claude-code", "cli", _TARGET_PATH_HINTS["claude-code"], " ".join(_shell_quote(p) for p in parts), tuple(notes)
    )


def _render_http_snippet(spec: _RenderSpec) -> RenderedConfig:
    port = _DEFAULT_HTTP_PORT if spec.http_port is None else spec.http_port
    tenant_line = (
        f'export MCP_HTTP_TENANT_ID="{_TENANT_PLACEHOLDER}"'
        if spec.runner == "docker"
        else f'# Non-loopback binds also require: export MCP_HTTP_TENANT_ID="{_TENANT_PLACEHOLDER}"'
    )
    lines = [
        f'export MCP_HTTP_AUTH_TOKEN="{_BEARER_PLACEHOLDER}"',
        tenant_line,
        *(f'export {k}="{v}"' for k, v in spec.env.items()),
    ]
    serve_flags = _http_serve_args(spec.script, port, cors=spec.cors, docker=(spec.runner == "docker"))
    if spec.runner == "uvx":
        launch = ["uvx", "--from", _PACKAGE_NAME, spec.script, *serve_flags]
    elif spec.runner == "uv":
        launch = ["uv", "run", spec.script, *serve_flags]
    elif spec.runner == "pip":
        launch = [spec.script, *serve_flags]
    else:
        launch = [
            "docker",
            "run",
            "--rm",
            "-p",
            f"127.0.0.1:{port}:{port}",
            "-e",
            "MCP_HTTP_AUTH_TOKEN",
            "-e",
            "MCP_HTTP_TENANT_ID",
            *(a for k in spec.env for a in ("-e", k)),
            _DOCKER_IMAGE,
            spec.script,
            *serve_flags,
        ]
    lines.extend(
        [
            " ".join(_shell_quote(p) for p in launch),
            f"# Streamable HTTP endpoint: {_http_endpoint(port)}",
            f"# Client header:            Authorization: Bearer {_BEARER_PLACEHOLDER}",
        ]
    )
    bind_note = (
        f"Container binds 0.0.0.0:{port} with auth+tenant while Docker publishes loopback-only 127.0.0.1:{port}:{port}."
        if spec.runner == "docker"
        else f"Server binds to loopback 127.0.0.1:{port} by default; set MCP_HTTP_HOST only behind TLS with auth+tenant."
    )
    notes = (
        bind_note,
        (
            "CORS is enabled with loopback-only default origins; pass --cors-origins for explicit remote origins."
            if spec.cors
            else "Pass cors=True (--cors) when connecting directly from a browser WebUI."
        ),
    )
    hint = _TARGET_PATH_HINTS["http"].replace("<port>", str(port))
    return RenderedConfig("http", "shell", hint, "\n".join(lines), notes)


# START_CONTRACT: render_client_config
# PURPOSE: Validate options and render a schema-valid, secret-free MCP configuration for one host.
# INPUTS: Target client name, runner, optional sources subset, http_port, cors, cdp_port, placeholder switches, server_name, profile.
# OUTPUTS: Frozen RenderedConfig with valid JSON, TOML, CLI, or shell content and operator notes; raises ValueError on invalid inputs.
# SIDE_EFFECTS: None (100% pure; never reads os.environ or touches disk).
# END_CONTRACT: render_client_config
def render_client_config(
    client: str,
    *,
    runner: str = "uvx",
    sources: Sequence[str] | str | None = None,
    http_port: int | None = None,
    cors: bool = False,
    cdp_port: int | None = None,
    include_official_api_placeholders: bool = False,
    include_price_history_placeholder: bool = False,
    server_name: str = "ru-marketplace",
    profile: str = "full",
) -> RenderedConfig:
    """Render a schema-valid MCP host configuration snippet with zero live secrets."""
    canonical_client = _normalize_choice(client, kind="client", allowed=SUPPORTED_CLIENTS, aliases=_CLIENT_ALIASES)
    canonical_runner = _normalize_choice(runner, kind="runner", allowed=SUPPORTED_RUNNERS)
    profile_key = _normalize_choice(profile, kind="profile", allowed=tuple(_PROFILE_SCRIPTS))
    spec = _RenderSpec(
        server_name=_validate_server_name(server_name),
        runner=canonical_runner,
        script=_PROFILE_SCRIPTS[profile_key],
        env=_build_env(
            sources_csv=_normalize_sources(sources),
            cdp_port=_validate_port(cdp_port, name="cdp_port"),
            include_official_api_placeholders=bool(include_official_api_placeholders),
            include_price_history_placeholder=bool(include_price_history_placeholder),
        ),
        http_port=_validate_port(http_port, name="http_port"),
        cors=bool(cors),
    )
    if canonical_client == "http":
        return _render_http_snippet(spec)
    if canonical_client == "codex":
        return _render_codex_toml(spec)
    if canonical_client == "claude-code":
        return _render_claude_code(spec)
    return _render_json_client(canonical_client, spec)


# END_BLOCK_RENDERERS
