"""Offline tests for one-command MCP client config generation (R-CLI-CLIENT-CONFIG)."""

from __future__ import annotations

import ast
import json
import shlex
import tomllib
from pathlib import Path

import pytest
from mcp_core.client_config import (
    SUPPORTED_CLIENTS,
    RenderedConfig,
    list_supported_clients,
    render_client_config,
)
from mcp_core.runtime_cli import parse_server_args

_FAKE_SECRETS = {
    "WB_API_KEY": "wb_live_secret_987654321_DO_NOT_LEAK",
    "OZON_CLIENT_ID": "9988776655",
    "OZON_API_KEY": "ozon_live_secret_abcdef123456_DO_NOT_LEAK",
    "YANDEX_MARKET_API_KEY": "ym_live_secret_xyz987654_DO_NOT_LEAK",
    "YANDEX_API_KEY": "ym_alias_secret_xyz987654_DO_NOT_LEAK",
    "AVITO_CLIENT_ID": "avito_id_secret_555666_DO_NOT_LEAK",
    "AVITO_CLIENT_SECRET": "avito_secret_777888_DO_NOT_LEAK",
    "MCP_HTTP_AUTH_TOKEN": "http_bearer_secret_000111_DO_NOT_LEAK",
    "MCP_HTTP_TENANT_ID": "tenant_secret_222333_DO_NOT_LEAK",
    "MCP_PRICE_HISTORY_DB": "/home/owner/private/secret_history.sqlite3",
}


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_supported_clients_exact_catalog() -> None:
    expected = (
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
    assert expected == SUPPORTED_CLIENTS
    assert list_supported_clients() == expected


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
@pytest.mark.parametrize(
    "client",
    ("claude-desktop", "cursor", "antigravity", "windsurf", "gemini-cli"),
)
def test_mcp_servers_json_clients_valid_schema(client: str) -> None:
    rendered = render_client_config(
        client,
        runner="uvx",
        sources=["wb", "ozon"],
        cdp_port=9225,
    )
    assert isinstance(rendered, RenderedConfig)
    assert rendered.client == client
    assert rendered.format == "json"
    assert rendered.target_path_hint
    assert rendered.notes

    doc = json.loads(rendered.content)
    assert "mcpServers" in doc
    entry = doc["mcpServers"]["ru-marketplace"]
    assert entry["command"] == "uvx"
    assert entry["args"] == ["--from", "ru-marketplace-mcp", "marketplace-mcp"]
    assert entry["env"]["MARKETPLACE_SOURCES"] == "wildberries,ozon"
    assert entry["env"]["CHROME_CDP_PORT"] == "9225"


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_vscode_uses_servers_schema_and_stdio_or_http_type() -> None:
    stdio = render_client_config("vscode", runner="uv", sources="@grocery")
    assert stdio.format == "json"
    assert ".vscode/mcp.json" in stdio.target_path_hint
    doc = json.loads(stdio.content)
    assert "servers" in doc
    assert "mcpServers" not in doc
    entry = doc["servers"]["ru-marketplace"]
    assert entry["type"] == "stdio"
    assert entry["command"] == "uv"
    assert entry["args"] == ["run", "marketplace-mcp"]
    assert entry["env"]["MARKETPLACE_SOURCES"] == "@grocery"

    http_cfg = render_client_config("vscode", http_port=8765)
    http_doc = json.loads(http_cfg.content)
    http_entry = http_doc["servers"]["ru-marketplace"]
    assert http_entry["type"] == "http"
    assert http_entry["url"] == "http://127.0.0.1:8765/mcp"
    assert "<YOUR_MCP_HTTP_AUTH_TOKEN>" in http_entry["headers"]["Authorization"]


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_codex_renders_valid_toml_with_env_and_http() -> None:
    stdio = render_client_config(
        "codex",
        runner="uvx",
        sources=["wb", "ym"],
        cdp_port=9223,
        include_official_api_placeholders=True,
        include_price_history_placeholder=True,
    )
    assert stdio.format == "toml"
    assert "config.toml" in stdio.target_path_hint
    parsed = tomllib.loads(stdio.content)
    server = parsed["mcp_servers"]["ru-marketplace"]
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", "ru-marketplace-mcp", "marketplace-mcp"]
    assert server["env"]["MARKETPLACE_SOURCES"] == "wildberries,yandex_market"
    assert server["env"]["CHROME_CDP_PORT"] == "9223"
    assert server["env"]["WB_API_KEY"] == "<YOUR_WB_API_TOKEN>"
    assert server["env"]["MCP_PRICE_HISTORY"] == "1"
    assert server["env"]["MCP_PRICE_HISTORY_DB"].startswith("<")

    http_cfg = render_client_config("codex", http_port=8123)
    parsed_http = tomllib.loads(http_cfg.content)
    http_server = parsed_http["mcp_servers"]["ru-marketplace"]
    assert http_server["url"] == "http://127.0.0.1:8123/mcp"
    assert http_server["bearer_token_env_var"] == "MCP_HTTP_AUTH_TOKEN"


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_claude_code_renders_cli_add_command() -> None:
    stdio = render_client_config("claude-code", runner="pip", sources="ozon,dns", cdp_port=9225)
    assert stdio.format == "cli"
    assert stdio.content.startswith("claude mcp add ru-marketplace ")
    assert "--scope user" in stdio.content
    assert "-e MARKETPLACE_SOURCES=ozon,dns" in stdio.content
    assert "-e CHROME_CDP_PORT=9225" in stdio.content
    assert "-- marketplace-mcp" in stdio.content

    http_cfg = render_client_config("claude-code", http_port=9000)
    assert "--transport http" in http_cfg.content
    assert "http://127.0.0.1:9000/mcp" in http_cfg.content
    assert "<YOUR_MCP_HTTP_AUTH_TOKEN>" in http_cfg.content


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_http_client_renders_serve_cors_and_bearer_placeholders() -> None:
    rendered = render_client_config(
        "http",
        runner="pip",
        http_port=8080,
        cors=True,
        sources="@hardware",
        include_official_api_placeholders=True,
    )
    assert rendered.client == "http"
    assert rendered.format == "shell"
    assert "marketplace-mcp serve --port 8080 --cors" in rendered.content
    assert "<YOUR_MCP_HTTP_AUTH_TOKEN>" in rendered.content
    assert "<YOUR_WB_API_TOKEN>" in rendered.content
    assert "http://127.0.0.1:8080/mcp" in rendered.content
    assert any("loopback" in note.lower() or "cors" in note.lower() for note in rendered.notes)


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_aliases_runners_profiles_and_to_dict_supported() -> None:
    claude = render_client_config("claude", runner="docker", sources="wb, @grocery, ym", profile="compare")
    assert claude.client == "claude-desktop"
    doc = json.loads(claude.content)
    entry = doc["mcpServers"]["ru-marketplace"]
    assert entry["command"] == "docker"
    assert "-i" in entry["args"]
    assert "compare-mcp" in entry["args"]
    assert "MARKETPLACE_SOURCES=wildberries,@grocery,yandex_market" in entry["args"]

    docker_http = render_client_config("http", runner="docker", sources="wb", http_port=8111, cors=True)
    assert "-e MARKETPLACE_SOURCES" in docker_http.content
    assert "--cors" in docker_http.content

    gemini = render_client_config("gemini", runner="pip", profile="decision", server_name="my_shop-1", cors=True)
    assert gemini.client == "gemini-cli"
    gdoc = json.loads(gemini.content)
    assert gdoc["mcpServers"]["my_shop-1"]["command"] == "decision-mcp"
    assert any("cors=True" in note for note in gemini.notes)
    as_dict = gemini.to_dict()
    assert as_dict["client"] == "gemini-cli"
    assert as_dict["format"] == "json"
    assert isinstance(as_dict["notes"], list)


@pytest.mark.req("R-CLI-CLIENT-CONFIG.no-live-secrets")
@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_never_reads_or_leaks_live_secrets_from_os_environ(
    client: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, val in _FAKE_SECRETS.items():
        monkeypatch.setenv(key, val)

    for include_api in (False, True):
        for include_hist in (False, True):
            rendered = render_client_config(
                client,
                include_official_api_placeholders=include_api,
                include_price_history_placeholder=include_hist,
                cors=(client == "http"),
                http_port=8443 if client == "http" else None,
            )
            combined = rendered.content + "\n" + "\n".join(rendered.notes)
            for secret_val in _FAKE_SECRETS.values():
                assert secret_val not in combined
                assert secret_val[:12] not in combined

            if include_api:
                assert "<YOUR_WB_API_TOKEN>" in combined
                assert "<YOUR_OZON_CLIENT_ID>" in combined
                assert "<YOUR_OZON_API_KEY>" in combined
                assert "<YOUR_YANDEX_MARKET_API_KEY>" in combined
                assert "<YOUR_AVITO_CLIENT_ID>" in combined
                assert "<YOUR_AVITO_CLIENT_SECRET>" in combined
            if include_hist:
                assert "<PATH_TO_PRICE_HISTORY_SQLITE_DB>" in combined


@pytest.mark.req("R-CLI-CLIENT-CONFIG.no-live-secrets")
def test_client_config_module_has_zero_os_environ_access() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "mcp_core" / "client_config.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "environ":
            pytest.fail("client_config.py must never access os.environ")
        if isinstance(node, ast.Name) and node.id == "getenv":
            pytest.fail("client_config.py must never call getenv")


@pytest.mark.req("R-CLI-CLIENT-CONFIG.validation")
def test_rejects_invalid_inputs_loudly() -> None:
    with pytest.raises(ValueError, match="unsupported client"):
        render_client_config("notepad")
    with pytest.raises(ValueError, match="unsupported runner"):
        render_client_config("cursor", runner="bash")
    with pytest.raises(ValueError, match="http_port"):
        render_client_config("http", http_port=0)
    with pytest.raises(ValueError, match="http_port"):
        render_client_config("http", http_port=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cdp_port"):
        render_client_config("cursor", cdp_port=70000)
    with pytest.raises(ValueError, match="cdp_port"):
        render_client_config("cursor", cdp_port=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="source"):
        render_client_config("cursor", sources="wb;rm -rf /")
    with pytest.raises(ValueError, match="source"):
        render_client_config("cursor", sources=["definitely_unknown_store"])
    with pytest.raises(ValueError, match="server_name"):
        render_client_config("codex", server_name="bad name;drop")
    with pytest.raises(ValueError, match="profile"):
        render_client_config("cursor", profile="bogus")
    with pytest.raises(ValueError, match="empty"):
        render_client_config("cursor", sources="")
    with pytest.raises(ValueError, match="empty"):
        render_client_config("cursor", sources=["  "])


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
@pytest.mark.parametrize("profile", ("full", "compare", "decision"))
@pytest.mark.parametrize("cors", (False, True))
def test_http_launch_args_validate_against_runtime_cli_for_all_profiles(profile: str, cors: bool) -> None:
    rendered = render_client_config("http", runner="uv", profile=profile, http_port=8123, cors=cors)
    launch_line = next(line for line in rendered.content.splitlines() if line.startswith("uv run "))
    tokens = shlex.split(launch_line)
    script = tokens[2]
    cli_args = tokens[3:]
    if profile == "full":
        assert script == "marketplace-mcp"
        assert cli_args[0] == "serve"
        parsed = parse_server_args(cli_args[1:], prog="marketplace-mcp serve", default_http=True)
    else:
        assert script == ("compare-mcp" if profile == "compare" else "decision-mcp")
        assert "serve" not in cli_args
        parsed = parse_server_args(cli_args, prog=script, default_http=False)
    assert parsed.error is None, f"Invalid CLI args for {profile}: {parsed.error} ({launch_line})"
    assert parsed.config is not None
    assert parsed.config.transport == "http"
    assert parsed.config.port == 8123
    assert parsed.config.cors.enabled is cors

    # Non-http clients with http_port also emit the matching server hint for compare/decision.
    for host in ("cursor", "codex", "claude-code"):
        cfg = render_client_config(host, profile=profile, http_port=8123, cors=cors)
        joined_notes = "\n".join(cfg.notes)
        assert script in joined_notes
        if profile != "full":
            assert f"{script} serve" not in joined_notes
            assert "--transport http" in joined_notes


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_docker_http_binds_container_all_interfaces_with_loopback_publish_and_tenant() -> None:
    for profile in ("full", "compare", "decision"):
        rendered = render_client_config("http", runner="docker", profile=profile, http_port=8200, cors=True)
        lines = rendered.content.splitlines()
        assert 'export MCP_HTTP_AUTH_TOKEN="<YOUR_MCP_HTTP_AUTH_TOKEN>"' in lines
        assert 'export MCP_HTTP_TENANT_ID="<YOUR_MCP_HTTP_TENANT_ID>"' in lines
        docker_line = next(line for line in lines if line.startswith("docker run "))
        tokens = shlex.split(docker_line)
        assert "-p" in tokens and "127.0.0.1:8200:8200" in tokens
        assert "-e" in tokens and "MCP_HTTP_TENANT_ID" in tokens
        assert "--host" in tokens and "0.0.0.0" in tokens
        script = "marketplace-mcp" if profile == "full" else f"{profile}-mcp"
        idx = tokens.index(script)
        cli_args = tokens[idx + 1 :]
        if profile == "full":
            assert cli_args[0] == "serve"
            parsed = parse_server_args(cli_args[1:], prog="marketplace-mcp serve", default_http=True)
        else:
            assert "serve" not in cli_args
            parsed = parse_server_args(cli_args, prog=script, default_http=False)
        assert parsed.error is None
        assert parsed.config is not None
        assert parsed.config.host == "0.0.0.0"
        assert parsed.config.port == 8200
        assert parsed.config.cors.enabled is True


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_category_preset_normalizes_hyphens_and_accepts_books() -> None:
    rendered = render_client_config("cursor", sources="@cross-border, @real-estate, @books")
    doc = json.loads(rendered.content)
    assert doc["mcpServers"]["ru-marketplace"]["env"]["MARKETPLACE_SOURCES"] == "@cross_border,@real_estate,@books"
