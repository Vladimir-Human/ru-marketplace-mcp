"""Console entrypoint dispatch must never turn a typo into a waiting MCP server."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from marketplace_connector import __main__ as entrypoint
from marketplace_connector import cli
from mcp_core import runtime


@pytest.fixture
def no_server_start(monkeypatch):
    def unexpected_start(*args, **kwargs):
        pytest.fail("operator commands must not start an MCP server")

    monkeypatch.setattr(runtime, "run_server", unexpected_start)


@pytest.mark.parametrize("argument", ["instal", "--bogus", "--version"])
def test_unknown_argument_exits_with_error(argument, monkeypatch, capsys, no_server_start):
    monkeypatch.setattr(sys, "argv", ["marketplace-mcp", argument])

    assert entrypoint.main() == 2
    assert "unknown command" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["install", "doctor"])
def test_operator_subcommands_forward_their_arguments(command, monkeypatch, no_server_start):
    received = []

    def fake_command(arguments):
        received.extend(arguments)
        return 17

    monkeypatch.setattr(cli, f"cmd_{command}", fake_command)
    monkeypatch.setattr(sys, "argv", ["marketplace-mcp", command, "source-or-client"])

    assert entrypoint.main() == 17
    assert received == ["source-or-client"]


@pytest.mark.parametrize("argument", ["-h", "--help"])
def test_help_does_not_start_the_server(argument, monkeypatch, capsys, no_server_start):
    monkeypatch.setattr(sys, "argv", ["marketplace-mcp", argument])

    assert entrypoint.main() == 0
    assert "Operator CLI" in capsys.readouterr().out


def test_no_arguments_starts_the_default_server(monkeypatch):
    server = object()
    received = []

    def fake_run_server(mcp, *, server_name):
        received.append((mcp, server_name))
        return 17

    monkeypatch.setattr(sys, "argv", ["marketplace-mcp"])
    monkeypatch.setitem(sys.modules, "marketplace_connector.server", SimpleNamespace(mcp=server))
    monkeypatch.setattr(runtime, "run_server", fake_run_server)

    assert entrypoint.main() == 17
    assert received == [(server, "marketplace")]


@pytest.mark.req("R-HTTP-CORS-PNA.cli-flags")
@pytest.mark.parametrize(
    "argv",
    [
        ["marketplace-mcp", "serve", "--port", "8765", "--cors"],
        ["marketplace-mcp", "--port", "8765", "--cors"],
    ],
)
def test_marketplace_serve_and_server_flags_launch_http_cors(argv, monkeypatch):
    server = object()
    received = []

    def fake_run_server(mcp, *, server_name, config=None):
        received.append((mcp, server_name, config))
        return 0

    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setitem(sys.modules, "marketplace_connector.server", SimpleNamespace(mcp=server))
    monkeypatch.setattr(runtime, "run_server", fake_run_server)

    assert entrypoint.main() == 0
    assert len(received) == 1
    mcp_obj, server_name, cfg = received[0]
    assert mcp_obj is server
    assert server_name == "marketplace"
    assert cfg is not None
    assert cfg.transport == "http"
    assert cfg.port == 8765
    assert cfg.cors.enabled is True
    assert cfg.cors.pna is True


@pytest.mark.req("R-HTTP-CORS-PNA.cli-flags")
def test_compare_and_decision_entrypoints_accept_http_cors_flags(monkeypatch):
    from compare_connector import __main__ as compare_entry

    server_cmp = object()
    server_dec = object()
    received = []

    def fake_run_server(mcp, *, server_name, config=None):
        received.append((mcp, server_name, config))
        return 0

    monkeypatch.setitem(sys.modules, "compare_connector.server", SimpleNamespace(mcp=server_cmp))
    monkeypatch.setitem(sys.modules, "compare_connector.decision_server", SimpleNamespace(mcp=server_dec))
    monkeypatch.setattr(runtime, "run_server", fake_run_server)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compare-mcp",
            "--transport",
            "http",
            "--port",
            "8765",
            "--cors",
            "--cors-origins",
            "https://*.trycloudflare.com,http://localhost:*",
        ],
    )
    assert compare_entry.main() == 0

    monkeypatch.setattr(sys, "argv", ["decision-mcp", "--port", "8766", "--cors", "--no-pna"])
    assert compare_entry.decision_main() == 0

    assert len(received) == 2
    assert received[0][0] is server_cmp
    assert received[0][1] == "compare"
    assert received[0][2].transport == "http"
    assert received[0][2].port == 8765
    assert received[0][2].cors.enabled is True
    assert received[0][2].cors.origins == ("https://*.trycloudflare.com", "http://localhost:*")
    assert received[0][2].cors.pna is True

    assert received[1][0] is server_dec
    assert received[1][1] == "decision"
    assert received[1][2].transport == "http"
    assert received[1][2].port == 8766
    assert received[1][2].cors.enabled is True
    assert received[1][2].cors.pna is False


@pytest.mark.req("R-HTTP-CORS-PNA.cli-flags")
def test_compare_and_decision_zero_args_stay_stdio_and_help_exits_zero(monkeypatch, capsys):
    from compare_connector import __main__ as compare_entry

    server_cmp = object()
    server_dec = object()
    received = []

    def fake_run_server(mcp, *, server_name):
        received.append((mcp, server_name))
        return 0

    monkeypatch.setitem(sys.modules, "compare_connector.server", SimpleNamespace(mcp=server_cmp))
    monkeypatch.setitem(sys.modules, "compare_connector.decision_server", SimpleNamespace(mcp=server_dec))
    monkeypatch.setattr(runtime, "run_server", fake_run_server)

    monkeypatch.setattr(sys, "argv", ["compare-mcp"])
    assert compare_entry.main() == 0
    monkeypatch.setattr(sys, "argv", ["decision-mcp"])
    assert compare_entry.decision_main() == 0
    assert received == [(server_cmp, "compare"), (server_dec, "decision")]

    monkeypatch.setattr(sys, "argv", ["compare-mcp", "--help"])
    assert compare_entry.main() == 0
    assert "--cors" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["marketplace-mcp", "serve", "--help"])
    assert entrypoint.main() == 0
    assert "--cors-origins" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["compare-mcp", "--bogus"])
    assert compare_entry.main() == 2
    assert "unknown server option" in capsys.readouterr().err
