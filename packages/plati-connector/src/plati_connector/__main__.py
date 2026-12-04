"""Entry point for the Plati.market MCP server.

Exposed as the ``plati-mcp`` console script:

    uv run --frozen --directory /path/to/ru-marketplace-mcp plati-mcp

stdio is the default transport. Set ``MCP_TRANSPORT=http`` for HTTP deployment.
Nothing here may write to stdout, which the JSON-RPC stream owns.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from plati_connector.server import mcp

    return run_server(mcp, server_name="plati")


if __name__ == "__main__":
    sys.exit(main())
