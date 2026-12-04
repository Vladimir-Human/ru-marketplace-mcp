"""Entry point for the Uteka (uteka.ru) MCP server.

Exposed as the ``uteka-mcp`` console script. Transport selection lives in
``mcp_core.runtime`` (stdio by default; set ``MCP_TRANSPORT=http`` for HTTP).
Nothing here may write to stdout, which the JSON-RPC stream owns.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from uteka_connector.server import mcp

    return run_server(mcp, server_name="uteka")


if __name__ == "__main__":
    sys.exit(main())
