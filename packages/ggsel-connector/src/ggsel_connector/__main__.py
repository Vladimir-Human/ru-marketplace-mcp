"""Entry point for the GGSel MCP server.

Exposed as the ``ggsel-mcp`` console script:

    uv run --frozen --directory /path/to/ru-marketplace-mcp ggsel-mcp

stdio is the default transport. Set ``MCP_TRANSPORT=http`` for HTTP deployment.
Nothing here may write to stdout, which the JSON-RPC stream owns.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from ggsel_connector.server import mcp

    return run_server(mcp, server_name="ggsel")


if __name__ == "__main__":
    sys.exit(main())
