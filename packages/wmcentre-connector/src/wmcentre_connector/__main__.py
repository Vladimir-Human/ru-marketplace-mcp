"""Entry point for the WMCentre MCP server.

Exposed as the ``wmcentre-mcp`` console script:

    uv run --frozen --directory /path/to/ru-marketplace-mcp wmcentre-mcp

stdio is the default transport. Set ``MCP_TRANSPORT=http`` for HTTP deployment.
Nothing here may write to stdout, which the JSON-RPC stream owns.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from wmcentre_connector.server import mcp

    return run_server(mcp, server_name="wmcentre")


if __name__ == "__main__":
    sys.exit(main())
