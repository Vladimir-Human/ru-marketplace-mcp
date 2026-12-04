"""Entry point for the Perekrestok (perekrestok.ru) MCP server.

Exposed as the ``perekrestok-mcp`` console script. stdio is the default
transport; set ``MCP_TRANSPORT=http`` for HTTP — see docs/DEPLOYMENT.md.
Diagnostics go to stderr; nothing here may write to stdout.
"""

from __future__ import annotations

import sys


def main() -> int:
    """Run the server on the transport selected by the environment (stdio default)."""
    from mcp_core.runtime import run_server

    from perekrestok_connector.server import mcp

    return run_server(mcp, server_name="perekrestok")


if __name__ == "__main__":
    sys.exit(main())
