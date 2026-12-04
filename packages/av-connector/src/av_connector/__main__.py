"""Console-script entry point for ``av-mcp``."""

from __future__ import annotations

from av_connector.server import mcp


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
