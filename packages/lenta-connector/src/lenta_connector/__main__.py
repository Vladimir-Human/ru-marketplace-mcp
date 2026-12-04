"""Entry point for the Lenta (lenta.com) MCP server.

Exposed as the ``lenta-mcp`` console script, so MCP client configs can spawn
the server without knowing where the package lives on disk.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from lenta_connector.server import mcp

    return run_server(mcp, server_name="lenta")


if __name__ == "__main__":
    sys.exit(main())
