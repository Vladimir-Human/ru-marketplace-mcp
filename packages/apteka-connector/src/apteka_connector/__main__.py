"""Entry point for the Apteka.ru MCP server."""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from apteka_connector.server import mcp

    return run_server(mcp, server_name="apteka")


if __name__ == "__main__":
    sys.exit(main())
