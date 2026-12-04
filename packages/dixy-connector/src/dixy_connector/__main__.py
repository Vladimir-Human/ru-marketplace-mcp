"""Console-script entry point for ``dixy-mcp``."""

from __future__ import annotations

from dixy_connector.server import mcp


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
