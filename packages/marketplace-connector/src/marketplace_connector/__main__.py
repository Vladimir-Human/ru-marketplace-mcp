"""Entry point for the unified marketplace MCP server.

Exposed as the ``marketplace-mcp`` console script. stdio is the default
transport; set ``MCP_TRANSPORT=http`` for HTTP — see docs/DEPLOYMENT.md.
Diagnostics go to stderr; nothing here may write to stdout.
"""

from __future__ import annotations

import sys


def serve_cli(argv: list[str], *, prog: str = "marketplace-mcp", default_http: bool = False) -> int:
    """Parse server transport/CORS flags and launch the unified marketplace server."""
    from mcp_core.runtime_cli import run_server_cli

    def _load():
        from marketplace_connector.server import mcp

        return mcp

    return run_server_cli(
        _load, server_name="marketplace", argv=argv, prog=prog, default_http=default_http, out=sys.stdout
    )


def main() -> int:
    """Run the server, or the install/doctor CLI when a subcommand is given.

    ``marketplace-mcp`` with no arguments starts the MCP server; with
    ``install`` or ``doctor`` it runs the operator CLI and exits. Subcommands
    go to stdout freely — only the server path owns the JSON-RPC stream.
    """
    if len(sys.argv) > 1:
        from mcp_core.runtime_cli import is_server_flag

        if is_server_flag(sys.argv[1]):
            return serve_cli(sys.argv[1:], prog="marketplace-mcp", default_http=False)

        from marketplace_connector.cli import main as cli_main

        return cli_main(sys.argv[1:])

    from mcp_core.runtime import run_server

    from marketplace_connector.server import mcp

    return run_server(mcp, server_name="marketplace")


if __name__ == "__main__":
    sys.exit(main())
