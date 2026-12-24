"""Real loopback HTTP + CLI tests for opt-in CORS and Chrome PNA (R-HTTP-CORS-PNA).

Spawns real loopback Streamable HTTP servers via ``mcp_core.runtime.run_server``
(no mocked ASGI/HTTP layer) to verify preflight, PNA, origin matching, credentials
guards, BearerAuth + tenant interplay, and CLI flags across entrypoints.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

TOKEN = "cors-loopback-token"
TENANT = "tenant-alpha"

_SERVER = textwrap.dedent(
    """
    from fastmcp import FastMCP
    from mcp_core.runtime import run_server

    mcp = FastMCP("cors-probe")

    @mcp.tool
    def ping(value: str = "ok") -> dict[str, str]:
        return {"pong": value}

    @mcp.tool
    def boom() -> str:
        raise ValueError("secret leak https://user:topsecret@proxy.example:8080/path")

    raise SystemExit(run_server(mcp, server_name="cors-probe"))
    """
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _run_loopback_server(tmp_path: Path, extra_env: dict[str, str]) -> Iterator[str]:
    script = tmp_path / "server.py"
    script.write_text(_SERVER, encoding="utf-8")
    log_path = tmp_path / "server.log"
    log = log_path.open("wb")
    port = _free_port()
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("MCP_HTTP_") or key == "MCP_TRANSPORT":
            env.pop(key, None)
    env.update(MCP_TRANSPORT="http", MCP_HTTP_PORT=str(port))
    env.update(extra_env)
    proc = subprocess.Popen([sys.executable, str(script)], env=env, stdout=subprocess.DEVNULL, stderr=log)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    log.flush()
                    stderr = log_path.read_text(encoding="utf-8", errors="replace")
                    pytest.fail(f"loopback server did not start: {stderr[-2000:]}")
                time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def _parse_mcp_payload(response: httpx.Response) -> dict:
    """Decode either direct JSON or text/event-stream MCP Streamable HTTP response."""
    ctype = response.headers.get("content-type", "")
    if "application/json" in ctype:
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    raise AssertionError(f"Could not parse MCP payload (ctype={ctype!r}): {response.text[:400]!r}")


def _init_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "browser-test", "version": "1.0"},
        },
    }


@pytest.mark.req("R-HTTP-CORS-PNA.opt-in-default")
async def test_cors_off_by_default_emits_no_cors_headers(tmp_path: Path):
    """Default HTTP server emits zero Access-Control-* headers even when origins env is set."""
    with _run_loopback_server(
        tmp_path,
        {"MCP_HTTP_CORS_ORIGINS": "https://*.trycloudflare.com"},
    ) as url:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                url,
                json=_init_payload(),
                headers={
                    "Origin": "https://chat-demo.trycloudflare.com",
                    "Accept": "application/json, text/event-stream",
                },
            )
            cors_headers = {k: v for k, v in resp.headers.items() if k.lower().startswith("access-control-")}
            assert cors_headers == {}


@pytest.mark.req("R-HTTP-CORS-PNA.preflight-and-pna", "R-HTTP-CORS-PNA.http-auth-and-mcp")
async def test_cors_pna_preflight_and_authenticated_mcp_roundtrip(tmp_path: Path):
    """OPTIONS preflight passes 204 before BearerAuth; authenticated MCP POST succeeds with CORS/PNA."""
    origin = "https://chat-demo.trycloudflare.com"
    with _run_loopback_server(
        tmp_path,
        {
            "MCP_HTTP_CORS": "1",
            "MCP_HTTP_CORS_ORIGINS": "https://*.trycloudflare.com,http://localhost:*",
            "MCP_HTTP_AUTH_TOKEN": TOKEN,
            "MCP_HTTP_TENANT_ID": TENANT,
        },
    ) as url:
        async with httpx.AsyncClient(timeout=15) as client:
            # 1. Browser preflight WITHOUT Authorization header must return 204 + CORS + PNA.
            preflight = await client.options(
                url,
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type, authorization, mcp-session-id, x-mcp-tenant",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            assert preflight.status_code == 204
            assert preflight.headers.get("access-control-allow-origin") == origin
            assert preflight.headers.get("access-control-allow-credentials") == "true"
            assert preflight.headers.get("access-control-allow-private-network") == "true"
            assert preflight.headers.get("access-control-max-age") == "86400"
            allow_methods = {
                m.strip().upper() for m in preflight.headers.get("access-control-allow-methods", "").split(",")
            }
            assert {"GET", "POST", "DELETE", "OPTIONS"} <= allow_methods
            allow_headers = {
                h.strip().lower() for h in preflight.headers.get("access-control-allow-headers", "").split(",")
            }
            assert {
                "content-type",
                "accept",
                "authorization",
                "mcp-session-id",
                "mcp-protocol-version",
                "last-event-id",
                "x-mcp-tenant",
            } <= allow_headers
            expose_headers = {
                h.strip().lower() for h in preflight.headers.get("access-control-expose-headers", "").split(",")
            }
            assert {"mcp-session-id", "mcp-protocol-version", "content-type"} <= expose_headers
            vary = {v.strip().lower() for v in preflight.headers.get("vary", "").split(",")}
            assert "origin" in vary
            assert "access-control-request-private-network" in vary

            # 2. Disallowed origin must be rejected on both OPTIONS and POST with zero ACAO.
            bad_preflight = await client.options(
                url,
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            assert bad_preflight.status_code == 403
            assert "access-control-allow-origin" not in bad_preflight.headers
            assert "access-control-allow-credentials" not in bad_preflight.headers
            assert "access-control-allow-private-network" not in bad_preflight.headers

            bad_post = await client.post(
                url,
                json=_init_payload(),
                headers={
                    "Origin": "https://evil.example",
                    "Authorization": f"Bearer {TOKEN}",
                    "X-MCP-Tenant": TENANT,
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert bad_post.status_code == 403
            assert "access-control-allow-origin" not in bad_post.headers

            # 3. Allowed origin WITHOUT Authorization must still be refused by BearerAuthMiddleware.
            unauth = await client.post(
                url,
                json=_init_payload(),
                headers={
                    "Origin": origin,
                    "Accept": "application/json, text/event-stream",
                },
            )
            unauth_payload = _parse_mcp_payload(unauth)
            assert "error" in unauth_payload
            assert "HTTP bearer authentication required" in json.dumps(unauth_payload)
            assert unauth.headers.get("access-control-allow-origin") == origin

            # 4. Allowed origin WITH Authorization + X-MCP-Tenant succeeds for initialize & tools/list.
            auth_headers = {
                "Origin": origin,
                "Authorization": f"Bearer {TOKEN}",
                "X-MCP-Tenant": TENANT,
                "Accept": "application/json, text/event-stream",
            }
            init_resp = await client.post(url, json=_init_payload(), headers=auth_headers)
            assert init_resp.status_code == 200
            assert init_resp.headers.get("access-control-allow-origin") == origin
            assert init_resp.headers.get("access-control-allow-credentials") == "true"
            assert init_resp.headers.get("access-control-allow-private-network") == "true"
            init_expose = {
                h.strip().lower() for h in init_resp.headers.get("access-control-expose-headers", "").split(",")
            }
            assert {"mcp-session-id", "mcp-protocol-version", "content-type"} <= init_expose
            init_data = _parse_mcp_payload(init_resp)
            assert init_data["result"]["serverInfo"]["name"] == "cors-probe"

            session_id = init_resp.headers.get("mcp-session-id")
            assert session_id

            # Send initialized notification + tools/list using the exposed session id.
            session_headers = {**auth_headers, "Mcp-Session-Id": session_id}
            notif_resp = await client.post(
                url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=session_headers,
            )
            assert notif_resp.status_code in (200, 202, 204)

            tools_resp = await client.post(
                url,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=session_headers,
            )
            assert tools_resp.status_code == 200
            assert tools_resp.headers.get("access-control-allow-origin") == origin
            tools_data = _parse_mcp_payload(tools_resp)
            tool_names = {t["name"] for t in tools_data["result"]["tools"]}
            assert {"ping", "boom"} <= tool_names

            # 5. ToolErrorRedactionMiddleware still redacts secrets over CORS HTTP.
            boom_resp = await client.post(
                url,
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "boom", "arguments": {}}},
                headers=session_headers,
            )
            assert boom_resp.status_code == 200
            assert "topsecret" not in boom_resp.text


@pytest.mark.req("R-HTTP-CORS-PNA.origin-and-credentials")
async def test_wildcard_cors_never_emits_allow_credentials_and_pna_can_be_disabled(tmp_path: Path):
    """Explicit '*' emits literal '*' with NO Allow-Credentials; MCP_HTTP_CORS_PNA=0 omits PNA header."""
    with _run_loopback_server(
        tmp_path,
        {
            "MCP_HTTP_CORS": "1",
            "MCP_HTTP_CORS_ORIGINS": "*",
            "MCP_HTTP_CORS_PNA": "0",
        },
    ) as url:
        async with httpx.AsyncClient(timeout=15) as client:
            preflight = await client.options(
                url,
                headers={
                    "Origin": "https://random-client.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            assert preflight.status_code == 204
            assert preflight.headers.get("access-control-allow-origin") == "*"
            assert "access-control-allow-credentials" not in preflight.headers
            assert "access-control-allow-private-network" not in preflight.headers

            init_resp = await client.post(
                url,
                json=_init_payload(),
                headers={
                    "Origin": "https://random-client.example",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert init_resp.status_code == 200
            assert init_resp.headers.get("access-control-allow-origin") == "*"
            assert "access-control-allow-credentials" not in init_resp.headers
            assert "access-control-allow-private-network" not in init_resp.headers


@pytest.mark.req("R-HTTP-CORS-PNA.origin-and-credentials", "R-HTTP-CORS-PNA.preflight-and-pna")
async def test_loopback_default_origins_and_non_browser_client_over_loopback_http(tmp_path: Path):
    """Default origins allow loopback browser origins, reject remote origins, and pass originless clients."""
    with _run_loopback_server(tmp_path, {"MCP_HTTP_CORS": "1"}) as url:
        async with httpx.AsyncClient(timeout=15) as client:
            ok_opt = await client.options(
                url,
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            assert ok_opt.status_code == 204
            assert ok_opt.headers.get("access-control-allow-origin") == "http://localhost:5173"
            assert ok_opt.headers.get("access-control-allow-credentials") == "true"
            assert ok_opt.headers.get("access-control-allow-private-network") == "true"

            # Remote tunnel origin is NOT trusted by default; must be explicitly allowlisted.
            denied_opt = await client.options(
                url,
                headers={"Origin": "https://unlisted.trycloudflare.com", "Access-Control-Request-Method": "POST"},
            )
            assert denied_opt.status_code == 403
            assert "access-control-allow-origin" not in denied_opt.headers

            # Non-browser MCP client (no Origin header) still works normally.
            direct = await client.post(
                url,
                json=_init_payload(),
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert direct.status_code == 200
            assert "access-control-allow-origin" not in direct.headers
            assert "origin" in {v.strip().lower() for v in direct.headers.get("vary", "").split(",")}
            assert _parse_mcp_payload(direct)["result"]["serverInfo"]["name"] == "cors-probe"


# ---------------------------------------------------------------------------
# Pure unit tests for mcp_core.http_cors, runtime wiring, and runtime_cli
# ---------------------------------------------------------------------------


@pytest.mark.req("R-HTTP-CORS-PNA.opt-in-default")
def test_resolve_cors_config_defaults_and_opt_in_guards():
    from mcp_core import http_cors, runtime

    # Default off even when origins or PNA env vars are present.
    off = http_cors.resolve_cors_config(
        {
            http_cors.ENV_HTTP_CORS_ORIGINS: "https://*.trycloudflare.com",
            http_cors.ENV_HTTP_CORS_PNA: "1",
        }
    )
    assert off.enabled is False

    # Explicit false keeps CORS off.
    for falsy in ("0", "false", "no", "off", " FALSE "):
        assert http_cors.resolve_cors_config({http_cors.ENV_HTTP_CORS: falsy}).enabled is False

    # Explicit true enables loopback defaults and PNA=True.
    for truthy in ("1", "true", "yes", "on", " TRUE "):
        on = http_cors.resolve_cors_config({http_cors.ENV_HTTP_CORS: truthy})
        assert on.enabled is True
        assert on.origins == http_cors.DEFAULT_CORS_ORIGINS
        assert on.pna is True

    # Invalid boolean fails loudly.
    with pytest.raises(ValueError, match="MCP_HTTP_CORS"):
        http_cors.resolve_cors_config({http_cors.ENV_HTTP_CORS: "maybe"})
    with pytest.raises(ValueError, match="MCP_HTTP_CORS_PNA"):
        http_cors.resolve_cors_config({http_cors.ENV_HTTP_CORS: "1", http_cors.ENV_HTTP_CORS_PNA: "sometimes"})
    with pytest.raises(ValueError, match="MCP_HTTP_CORS_ORIGINS"):
        http_cors.resolve_cors_config({http_cors.ENV_HTTP_CORS: "1", http_cors.ENV_HTTP_CORS_ORIGINS: " , , "})

    # stdio ignores bad MCP_HTTP_CORS values so default stdio configs never break.
    stdio_cfg = runtime.resolve_transport({runtime.ENV_TRANSPORT: "stdio", http_cors.ENV_HTTP_CORS: "bogus"})
    assert stdio_cfg.transport == "stdio"
    assert stdio_cfg.cors.enabled is False


@pytest.mark.req("R-HTTP-CORS-PNA.origin-and-credentials")
@pytest.mark.parametrize(
    ("patterns", "origin", "expected_allowed", "expected_acao", "expected_creds"),
    [
        # Loopback defaults
        (
            ("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"),
            "http://localhost",
            True,
            "http://localhost",
            True,
        ),
        (
            ("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"),
            "http://localhost:3000",
            True,
            "http://localhost:3000",
            True,
        ),
        (
            ("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"),
            "http://127.0.0.1:8765",
            True,
            "http://127.0.0.1:8765",
            True,
        ),
        (
            ("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"),
            "http://[::1]:5173",
            True,
            "http://[::1]:5173",
            True,
        ),
        (("http://localhost:*",), "https://localhost:3000", False, None, False),
        (("http://localhost:*",), "http://localhost.evil.com:3000", False, None, False),
        # Exact origin & default port semantics
        (
            ("https://colab.research.google.com",),
            "https://colab.research.google.com",
            True,
            "https://colab.research.google.com",
            True,
        ),
        (
            ("https://colab.research.google.com",),
            "https://colab.research.google.com:443",
            True,
            "https://colab.research.google.com:443",
            True,
        ),
        (("https://colab.research.google.com",), "https://colab.research.google.com:8443", False, None, False),
        (("https://colab.research.google.com",), "http://colab.research.google.com", False, None, False),
        (("https://colab.research.google.com",), "https://colab.research.google.com.evil.com", False, None, False),
        # Subdomain wildcard
        (
            ("https://*.trycloudflare.com",),
            "https://chat-abc.trycloudflare.com",
            True,
            "https://chat-abc.trycloudflare.com",
            True,
        ),
        (
            ("https://*.trycloudflare.com",),
            "https://a.b.trycloudflare.com",
            True,
            "https://a.b.trycloudflare.com",
            True,
        ),
        (("https://*.trycloudflare.com",), "https://trycloudflare.com", False, None, False),
        (("https://*.trycloudflare.com",), "https://evil-trycloudflare.com", False, None, False),
        (("https://*.trycloudflare.com",), "https://a.trycloudflare.com.evil.com", False, None, False),
        (("https://*.trycloudflare.com",), "http://chat-abc.trycloudflare.com", False, None, False),
        (("https://*.trycloudflare.com",), "https://chat-abc.trycloudflare.com:8443", False, None, False),
        # Literal wildcard '*' NEVER sets allow_credentials and emits literal '*'
        (("*",), "https://any-app.example", True, "*", False),
        (("*",), "null", False, None, False),
        (("*",), "file://", False, None, False),
        (("*",), "https://evil.example\r\nX-Injected: 1", False, None, False),
        # Mixed explicit + wildcard: explicit gets credentials, fallback gets literal '*' without credentials
        (
            ("*", "https://colab.research.google.com"),
            "https://colab.research.google.com",
            True,
            "https://colab.research.google.com",
            True,
        ),
        (("*", "https://colab.research.google.com"), "https://other.example", True, "*", False),
        # Malformed / hostile origins
        (("http://localhost:*",), "http://user@localhost:3000", False, None, False),
        (("http://localhost:*",), "http://localhost:3000/path", False, None, False),
        (("http://localhost:*",), "http://localhost:99999", False, None, False),
        (("http://localhost:*",), "javascript:alert(1)", False, None, False),
        (("http://localhost:*",), "", False, None, False),
    ],
)
def test_origin_matching_and_credentials_invariants(patterns, origin, expected_allowed, expected_acao, expected_creds):
    from mcp_core.http_cors import CorsConfig

    cfg = CorsConfig(enabled=True, origins=patterns, pna=True)
    decision = cfg.match_origin(origin)
    assert decision.allowed is expected_allowed
    assert decision.allow_origin == expected_acao
    assert decision.allow_credentials is expected_creds
    if decision.allow_origin == "*":
        assert decision.allow_credentials is False


@pytest.mark.req("R-HTTP-CORS-PNA.origin-and-credentials")
@pytest.mark.parametrize(
    "bad_pattern",
    [
        "",
        "null",
        "https://*",
        "http://*",
        "https://*.com",
        "https://*.*.example.com",
        "https://foo*.example.com",
        "https://*.127.0.0.1",
        "https://example.com/path",
        "https://user@example.com",
        "ftp://example.com",
        "https://example.com:0",
        "https://example.com:70000",
        "https://example.com\r\nX-Bad: 1",
    ],
)
def test_invalid_or_overbroad_cors_origin_patterns_fail_loudly(bad_pattern):
    from mcp_core.http_cors import compile_origin_pattern

    with pytest.raises(ValueError):
        compile_origin_pattern(bad_pattern)


@pytest.mark.req("R-HTTP-CORS-PNA.preflight-and-pna")
def test_preflight_allow_headers_sanitizes_injection_and_merges_vary():
    from mcp_core.http_cors import _merge_headers, _resolve_allow_headers

    resolved = _resolve_allow_headers("content-type, X-Custom-Client, bad header, evil\r\nX-Injected: 1, x-mcp-tenant")
    tokens = [item.strip() for item in resolved.split(",")]
    assert "X-Custom-Client" in tokens
    assert "Mcp-Session-Id" in tokens
    assert "X-MCP-Tenant" in tokens
    assert not any("\r" in t or "\n" in t or "bad header" in t for t in tokens)

    merged = _merge_headers(
        [
            (b"content-type", b"application/json"),
            (b"access-control-allow-origin", b"https://stale.example"),
            (b"vary", b"Accept-Encoding, Origin"),
        ],
        [(b"access-control-allow-origin", b"http://localhost:3000")],
        ("Origin", "Access-Control-Request-Private-Network"),
    )
    header_map = {k.lower(): v for k, v in merged}
    assert header_map[b"access-control-allow-origin"] == b"http://localhost:3000"
    assert header_map[b"vary"] == b"Accept-Encoding, Origin, Access-Control-Request-Private-Network"


@pytest.mark.req("R-HTTP-CORS-PNA.http-auth-and-mcp", "R-HTTP-CORS-PNA.opt-in-default")
@pytest.mark.parametrize(
    ("guard", "configured", "forward"),
    [(None, None, True), ("auto", None, True), (False, None, False), (True, ["https://trusted.example"], False)],
)
def test_run_server_cors_wiring_keeps_non_loopback_auth_and_warns_on_wildcard(
    monkeypatch, caplog, guard, configured, forward
):
    import logging

    from mcp_core import http_cors, runtime

    class _RecordingMCP:
        def __init__(self) -> None:
            self.run_calls: list[dict] = []
            self.middlewares: list[object] = []

        def add_middleware(self, mw) -> None:
            self.middlewares.append(mw)

        def run(self, **kwargs) -> None:
            self.run_calls.append(kwargs)

    # 1. Non-loopback with CORS enabled STILL refuses startup without auth token and tenant id.
    monkeypatch.setenv(runtime.ENV_TRANSPORT, "http")
    monkeypatch.setenv(runtime.ENV_HTTP_HOST, "0.0.0.0")
    monkeypatch.setenv(http_cors.ENV_HTTP_CORS, "1")
    monkeypatch.delenv(runtime.ENV_HTTP_AUTH_TOKEN, raising=False)
    monkeypatch.delenv(runtime.ENV_HTTP_TENANT_ID, raising=False)
    with pytest.raises(ValueError, match="MCP_HTTP_AUTH_TOKEN"):
        runtime.run_server(_RecordingMCP(), server_name="probe")

    monkeypatch.setenv(runtime.ENV_HTTP_AUTH_TOKEN, "secret")
    with pytest.raises(ValueError, match="MCP_HTTP_TENANT_ID"):
        runtime.run_server(_RecordingMCP(), server_name="probe")

    import fastmcp

    monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", guard, raising=False)
    monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", configured, raising=False)

    # 2. Loopback with wildcard '*' passes Starlette Middleware and logs a warning.
    monkeypatch.setenv(runtime.ENV_HTTP_HOST, "127.0.0.1")
    monkeypatch.setenv(http_cors.ENV_HTTP_CORS_ORIGINS, "*")
    fake = _RecordingMCP()
    from mcp_core.logging import make_stderr_logger

    logger = make_stderr_logger("mcp_connector")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="mcp_connector"):
            assert runtime.run_server(fake, server_name="probe") == 0
    finally:
        logger.removeHandler(caplog.handler)

    assert len(fake.run_calls) == 1
    call = fake.run_calls[0]
    assert "middleware" in call and len(call["middleware"]) == 1
    if forward:
        assert call["allowed_origins"] == ["*"]
    else:
        assert "allowed_origins" not in call
    assert call["middleware"][0].cls is http_cors.CorsPnaMiddleware
    assert any("http_cors_wildcard" in rec.getMessage() for rec in caplog.records)


@pytest.mark.req("R-HTTP-CORS-PNA.cli-flags")
def test_runtime_cli_flag_parsing_env_merging_and_validation():
    import io

    from mcp_core import runtime, runtime_cli

    # `serve` with no flags implies http with CORS off.
    res = runtime_cli.parse_server_args([], env={}, prog="marketplace-mcp serve", default_http=True)
    assert res.exit_code == 0 and res.config is not None
    assert res.config.transport == "http"
    assert res.config.cors.enabled is False

    # `serve --port 8765 --cors` implies http + loopback CORS + PNA on.
    res = runtime_cli.parse_server_args(
        ["--port", "8765", "--cors"], env={}, prog="marketplace-mcp serve", default_http=True
    )
    assert res.exit_code == 0 and res.config is not None
    assert res.config.transport == "http"
    assert res.config.port == 8765
    assert res.config.cors.enabled is True
    assert res.config.cors.pna is True

    # `--cors-origins` implies CORS on and supports --flag=value syntax; CLI overrides env.
    res = runtime_cli.parse_server_args(
        ["--port=9100", "--cors-origins=https://*.trycloudflare.com,http://localhost:*", "--no-pna"],
        env={runtime.ENV_HTTP_PORT: "8000", runtime.ENV_HTTP_CORS: "0"},
        prog="compare-mcp",
        default_http=False,
    )
    assert res.exit_code == 0 and res.config is not None
    assert res.config.transport == "http"
    assert res.config.port == 9100
    assert res.config.cors.enabled is True
    assert res.config.cors.origins == ("https://*.trycloudflare.com", "http://localhost:*")
    assert res.config.cors.pna is False

    # Contradictory --transport stdio --cors fails with exit 2.
    bad = runtime_cli.parse_server_args(["--transport", "stdio", "--cors"], env={})
    assert bad.exit_code == 2 and bad.error is not None

    # Unknown flags, positional args, and missing values fail with exit 2 without loading server.
    for bad_argv in (["--unknown"], ["extra"], ["--port"], ["--port="], ["--cors=1"], ["--no-pna=1"]):
        out_buf, err_buf = io.StringIO(), io.StringIO()
        called = False

        def _should_not_load():
            nonlocal called
            called = True
            return object()

        rc = runtime_cli.run_server_cli(
            _should_not_load, server_name="probe", argv=bad_argv, prog="probe", out=out_buf, err=err_buf
        )
        assert rc == 2
        assert not called
        assert err_buf.getvalue()

    # --help prints usage without loading the server.
    out_buf, err_buf = io.StringIO(), io.StringIO()
    rc = runtime_cli.run_server_cli(
        lambda: pytest.fail("help must not load server"),
        server_name="probe",
        argv=["--help"],
        prog="probe",
        out=out_buf,
        err=err_buf,
    )
    assert rc == 0
    assert "--cors-origins" in out_buf.getvalue()
    assert not err_buf.getvalue()
