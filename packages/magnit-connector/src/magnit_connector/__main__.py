"""Entry point for the Magnit (magnit.ru) MCP server.

Exposed as the ``magnit-mcp`` console script, so MCP client configs can spawn
the server without knowing where the package lives on disk.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from magnit_connector.server import mcp

    return run_server(mcp, server_name="magnit")


if __name__ == "__main__":
    sys.exit(main())
